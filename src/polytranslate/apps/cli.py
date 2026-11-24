"""Operational CLI.

* ``polytranslate gen-secrets``  - create random local secret files (never overwrites)
* ``polytranslate config-check`` - validate configuration and print a safe summary
* ``polytranslate doctor``       - check connectivity to PostgreSQL and Redis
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
from polytranslate.core.config import Settings, get_settings
from polytranslate.core.logging import configure_logging, get_logger

_RETRY_INTERVAL_S: Final = 2.0
SECRET_FILES: Final = ("postgres_pw", "redis_pw")

# (settings, per-check timeout in seconds) -> None; raises on failure.
Check = Callable[[Settings, float], Awaitable[None]]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="polytranslate")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    gen = sub.add_parser("gen-secrets", help="create random secret files for docker compose")
    gen.add_argument("--dir", type=Path, default=Path("secrets"), help="target directory")
    sub.add_parser("config-check", help="validate configuration and print a safe summary")
    doctor = sub.add_parser("doctor", help="check connectivity to PostgreSQL and Redis")
    doctor.add_argument("--wait", type=float, default=0.0, help="keep retrying for N seconds")
    doctor.add_argument("--timeout", type=float, default=5.0, help="per-check timeout")
    return parser


def generate_secrets(directory: Path) -> list[Path]:
    """Create missing secret files with random values; existing files are left untouched.

    The directory is private (0700). Files are 0644 so the non-root container user can read
    the bind-mounted file; outside the container they stay protected by the directory mode.
    """
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    created: list[Path] = []
    for name in SECRET_FILES:
        path = directory / name
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(secrets.token_urlsafe(32))
        created.append(path)
    return created


def _format_validation_error(exc: ValidationError) -> str:
    # include_input=False: never echo configuration values (they may be secrets).
    lines = ["invalid configuration:"]
    for error in exc.errors(include_input=False, include_url=False):
        location = ".".join(str(part) for part in error["loc"]) or "settings"
        lines.append(f"  - {location.upper()}: {error['msg']}")
    return "\n".join(lines)


async def _check_postgres(settings: Settings, timeout_s: float) -> None:
    dsn = settings.postgres_dsn().get_secret_value()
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


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    if args.command == "gen-secrets":
        directory = cast(Path, args.dir)
        created = generate_secrets(directory)
        for name in SECRET_FILES:
            state = "created" if directory / name in created else "kept (already exists)"
            print(f"{directory / name}: {state}")
        return 0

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
    return 2  # pragma: no cover - argparse enforces a known command


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
