"""Operational CLI.

* ``polytranslate gen-secrets``  - create random local secret files (never overwrites)
* ``polytranslate add-session-key`` - add a new active version to the session key ring
* ``polytranslate config-check`` - validate configuration and print a safe summary
* ``polytranslate doctor``       - check connectivity to PostgreSQL and Redis
* ``polytranslate migrate``      - run database migrations (upgrade / downgrade / current)
* ``polytranslate telegram``     - manual Telegram login / status / logout (ADR-0010)
* ``polytranslate listener``     - Telegram listener service (ADR-0011)
* ``polytranslate relay``        - outbox relay service (ADR-0003)
* ``polytranslate translator``   - translation worker service (ADR-0012)
* ``polytranslate deliverer``    - delivery worker service (Phase 6)
* ``polytranslate bot``          - conversation bot, long polling (Phase 7)
* ``polytranslate janitor``      - media / retention cleanup (Phase 8)
* ``polytranslate healthcheck``  - Compose healthcheck from a service heartbeat (Phase 9)
* ``polytranslate outbox-status`` - pipeline health counts and active alerts (Phase 9)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Final, cast

import asyncpg
from pydantic import ValidationError
from redis.asyncio import Redis

from polytranslate import __version__
from polytranslate.core import heartbeat
from polytranslate.core.config import Settings, get_settings
from polytranslate.core.errors import KeyRingError
from polytranslate.core.logging import configure_logging, get_logger
from polytranslate.security.keyring import KeyRing, generate_key

_RETRY_INTERVAL_S: Final = 2.0
SESSION_KEYS_FILE: Final = "session_keys"
SECRET_FILES: Final = ("postgres_pw", "postgres_app_pw", "redis_pw", SESSION_KEYS_FILE)

# (settings, per-check timeout in seconds) -> None; raises on failure.
Check = Callable[[Settings, float], Awaitable[None]]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="polytranslate")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    gen = sub.add_parser("gen-secrets", help="create random secret files for docker compose")
    gen.add_argument("--dir", type=Path, default=Path("secrets"), help="target directory")
    add_key = sub.add_parser(
        "add-session-key", help="add a new active version to secrets/session_keys"
    )
    add_key.add_argument("--dir", type=Path, default=Path("secrets"), help="secrets directory")
    sub.add_parser("config-check", help="validate configuration and print a safe summary")
    doctor = sub.add_parser("doctor", help="check connectivity to PostgreSQL and Redis")
    doctor.add_argument("--wait", type=float, default=0.0, help="keep retrying for N seconds")
    doctor.add_argument("--timeout", type=float, default=5.0, help="per-check timeout")
    migrate = sub.add_parser("migrate", help="run database migrations (ADR-0009)")
    migrate_sub = migrate.add_subparsers(dest="migrate_command", required=True)
    up = migrate_sub.add_parser("upgrade", help="upgrade to a revision (default: head)")
    up.add_argument("revision", nargs="?", default="head")
    down = migrate_sub.add_parser("downgrade", help="downgrade to a revision (e.g. base)")
    down.add_argument("revision")
    migrate_sub.add_parser("current", help="show the current revision")
    telegram = sub.add_parser("telegram", help="manual Telegram account login check (ADR-0010)")
    telegram_sub = telegram.add_subparsers(dest="telegram_command", required=True)
    for name, text in (
        ("login", "log in and store the session encrypted"),
        ("status", "check the stored session against Telegram"),
        ("logout", "log out on Telegram and delete the stored session"),
    ):
        cmd = telegram_sub.add_parser(name, help=text)
        cmd.add_argument("--tg-user-id", type=int, required=True, help="Telegram user id")
        if name == "login":
            cmd.add_argument("--method", choices=("qr", "code"), default="qr")
    listener = sub.add_parser("listener", help="run the Telegram listener service (ADR-0011)")
    listener.add_argument("--shard-index", type=int, default=0)
    listener.add_argument("--shard-count", type=int, default=1)
    sub.add_parser("relay", help="run the outbox relay service (ADR-0003)")
    sub.add_parser("translator", help="run the translation worker service (ADR-0012)")
    sub.add_parser("deliverer", help="run the delivery worker service (Phase 6)")
    sub.add_parser("bot", help="run the conversation bot, long polling (Phase 7)")
    sub.add_parser("janitor", help="run the media / retention cleanup service (Phase 8)")
    status = sub.add_parser(
        "outbox-status", help="print pipeline health counts and the alerts that hold now"
    )
    status.add_argument("--check", action="store_true", help="exit 1 when an alert holds")
    health = sub.add_parser("healthcheck", help="exit 0 when a service's heartbeat is fresh")
    health.add_argument("service", choices=sorted(heartbeat.NAMES))
    health.add_argument("--max-age", type=float, default=heartbeat.DEFAULT_MAX_AGE_S)
    health.add_argument("--dir", type=Path, default=heartbeat.DEFAULT_DIR)
    return parser


class SecretPathError(Exception):
    """A secret path exists but is a folder, not a file."""


def _folder_message(paths: Sequence[Path]) -> str:
    # Docker creates an empty folder when the file behind a `secrets:` entry is missing; the
    # container then sees no secret and the cause is easy to miss.
    names = ", ".join(str(path) for path in paths)
    return (
        f"{names}: is a folder, not a file (Docker creates an empty folder when a secret file "
        "is missing). Delete the folder if it is empty, then run gen-secrets again"
    )


def generate_secrets(directory: Path) -> list[Path]:
    """Create missing secret files with random values; existing files are left untouched.

    The directory is private (0700). Files are 0644 so the non-root container user can read
    the bind-mounted file; outside the container they stay protected by the directory mode.
    Raises :class:`SecretPathError` before writing anything if a secret path is a folder.
    """
    blocked = [directory / name for name in SECRET_FILES if (directory / name).is_dir()]
    if blocked:
        raise SecretPathError(_folder_message(blocked))
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    created: list[Path] = []
    for name in SECRET_FILES:
        path = directory / name
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(_new_secret_value(name))
        created.append(path)
    return created


def _new_secret_value(name: str) -> str:
    if name == SESSION_KEYS_FILE:
        return KeyRing({1: generate_key()}).serialize().get_secret_value()
    return secrets.token_urlsafe(32)


def add_session_key(directory: Path) -> int:
    """Append a new key version to ``session_keys`` (atomic replace); returns the new version.

    Older versions are kept so existing ciphertexts stay readable until they are re-encrypted.
    """
    path = directory / SESSION_KEYS_FILE
    if path.is_dir():
        raise KeyRingError(_folder_message([path]))
    try:
        current = KeyRing.parse(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise KeyRingError(f"{path} does not exist (run gen-secrets first)") from None
    updated = current.with_new_key()
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(updated.serialize().get_secret_value())
        handle.flush()
        os.fsync(handle.fileno())
    tmp.replace(path)
    return updated.active_version


def _format_validation_error(exc: ValidationError) -> str:
    # include_input=False: never echo configuration values (they may be secrets).
    lines = ["invalid configuration:"]
    for error in exc.errors(include_input=False, include_url=False):
        location = ".".join(str(part) for part in error["loc"]) or "settings"
        lines.append(f"  - {location.upper()}: {error['msg']}")
    return "\n".join(lines)


async def _check_postgres(settings: Settings, timeout_s: float) -> None:
    # The login the services use (runtime role when configured).
    dsn = settings.app_dsn().get_secret_value()
    conn = await asyncpg.connect(dsn=dsn, timeout=timeout_s)
    try:
        await conn.fetchval("SELECT 1")
    finally:
        await conn.close()


async def _check_redis(settings: Settings, timeout_s: float) -> None:
    client = Redis.from_url(
        settings.redis_url().get_secret_value(),
        socket_connect_timeout=timeout_s,
        socket_timeout=timeout_s,
    )
    try:
        await cast(Awaitable[bool], client.ping())
    finally:
        await client.aclose()


async def _doctor(settings: Settings, *, wait_s: float, timeout_s: float) -> bool:
    log = get_logger("polytranslate.doctor")
    checks: dict[str, Check] = {"postgres": _check_postgres, "redis": _check_redis}
    pending = set(checks)
    deadline = time.monotonic() + wait_s
    while True:
        for name in sorted(pending):
            try:
                await checks[name](settings, timeout_s)
            except Exception as exc:  # noqa: BLE001 - report any failure and retry
                log.warning(
                    "dependency_unavailable",
                    dependency=name,
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
            else:
                log.info("dependency_ok", dependency=name)
                pending.discard(name)
        if not pending:
            log.info("doctor_ok")
            return True
        if time.monotonic() >= deadline:
            log.error("doctor_failed", unavailable=sorted(pending))
            return False
        await asyncio.sleep(_RETRY_INTERVAL_S)


def _cmd_gen_secrets(args: argparse.Namespace) -> int:
    directory = cast(Path, args.dir)
    try:
        created = generate_secrets(directory)
    except SecretPathError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for name in SECRET_FILES:
        state = "created" if directory / name in created else "kept (already exists)"
        print(f"{directory / name}: {state}")
    return 0


def _cmd_add_session_key(args: argparse.Namespace) -> int:
    try:
        version = add_session_key(cast(Path, args.dir))
    except KeyRingError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"session key version {version} added and now active; restart the services")
    return 0


def _cmd_migrate(args: argparse.Namespace) -> int:
    # Imported lazily: Alembic is only needed by this command.
    from polytranslate.db import migrate  # noqa: PLC0415

    log = get_logger("polytranslate.migrate")
    command = cast(str, args.migrate_command)
    if command == "upgrade":
        migrate.upgrade(cast(str, args.revision))
    elif command == "downgrade":
        migrate.downgrade(cast(str, args.revision))
    else:
        migrate.current()
        return 0
    log.info("migrate_done", action=command, revision=args.revision)
    return 0


def _cmd_telegram(settings: Settings, args: argparse.Namespace) -> int:
    if args.command != "telegram":  # pragma: no cover - argparse enforces a known command
        return 2
    # Imported lazily: Telethon is only needed by this command.
    from polytranslate.apps import telegram_cli  # noqa: PLC0415

    return asyncio.run(
        telegram_cli.run(
            settings,
            cast(str, args.telegram_command),
            tg_user_id=cast(int, args.tg_user_id),
            method=cast(str, getattr(args, "method", "qr")),
        )
    )


_SERVICE_COMMANDS: Final = frozenset(
    {"listener", "relay", "translator", "deliverer", "bot", "janitor"}
)


def _cmd_service(settings: Settings, args: argparse.Namespace) -> int:
    # Imported lazily: service code pulls in Telethon, Taskiq and aiohttp.
    from polytranslate.apps import services  # noqa: PLC0415

    command = cast(str, args.command)
    if command == "listener":
        return asyncio.run(
            services.run_listener(
                settings,
                shard_index=cast(int, args.shard_index),
                shard_count=cast(int, args.shard_count),
            )
        )
    if command == "relay":
        return asyncio.run(services.run_relay(settings))
    if command == "deliverer":
        return asyncio.run(services.run_deliverer(settings))
    if command == "bot":
        return asyncio.run(services.run_bot(settings))
    if command == "janitor":
        return asyncio.run(services.run_janitor(settings))
    return asyncio.run(services.run_translator(settings))


def _cmd_outbox_status(settings: Settings, args: argparse.Namespace) -> int:
    # Imported lazily: pulls in the database layer.
    from polytranslate.apps import services  # noqa: PLC0415

    text, code = asyncio.run(services.outbox_status(settings, check=bool(args.check)))
    print(text)
    return code


def _cmd_runtime(settings: Settings, args: argparse.Namespace) -> int:
    if args.command == "migrate":
        return _cmd_migrate(args)
    if args.command == "outbox-status":
        return _cmd_outbox_status(settings, args)
    if args.command in _SERVICE_COMMANDS:
        return _cmd_service(settings, args)
    return _cmd_telegram(settings, args)


def _cmd_healthcheck(args: argparse.Namespace) -> int:
    """Compose healthcheck: reads only the local heartbeat file, prints one short line."""
    path = heartbeat.heartbeat_path(cast(str, args.service), cast(Path, args.dir))
    age = heartbeat.beat_age(path)
    max_age = cast(float, args.max_age)
    if age is None:
        print(f"{args.service}: no heartbeat")
        return 1
    if age > max_age:
        print(f"{args.service}: stale heartbeat ({age:.0f}s > {max_age:.0f}s)")
        return 1
    print(f"{args.service}: ok ({age:.0f}s)")
    return 0


# Commands that work on local files and need no runtime configuration.
_OFFLINE_COMMANDS: Final[dict[str, Callable[[argparse.Namespace], int]]] = {
    "gen-secrets": _cmd_gen_secrets,
    "add-session-key": _cmd_add_session_key,
    "healthcheck": _cmd_healthcheck,
}


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    offline = _OFFLINE_COMMANDS.get(args.command)
    if offline is not None:
        return offline(args)

    try:
        settings = get_settings()
    except ValidationError as exc:
        print(_format_validation_error(exc), file=sys.stderr)
        return 2

    configure_logging(settings)

    if args.command == "config-check":
        print(json.dumps(settings.safe_summary(), indent=2, ensure_ascii=False))
        return 0
    if args.command == "doctor":
        ok = asyncio.run(_doctor(settings, wait_s=args.wait, timeout_s=args.timeout))
        return 0 if ok else 1
    return _cmd_runtime(settings, args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
