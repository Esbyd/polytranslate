"""Manual Telegram login check from the command line (Phase 3 exit criterion, ADR-0010).

    polytranslate telegram login  --tg-user-id <id> [--method qr|code]
    polytranslate telegram status --tg-user-id <id>
    polytranslate telegram logout --tg-user-id <id>

``--tg-user-id`` is the Telegram user id the session is stored under; in production the bot
supplies it. The login code and the 2FA password are read without echo and are never printed or
logged. The QR code is drawn in the terminal; its URL (a login token) is never printed.
"""

from __future__ import annotations

import getpass
import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Final

import segno
from sqlalchemy.pool import NullPool

from polytranslate.core.config import Settings
from polytranslate.core.errors import KeyRingError
from polytranslate.db.engine import create_engine, create_session_factory, system_scope
from polytranslate.db.repositories import KeyRegistry, UserDirectory
from polytranslate.security.crypto import SessionCipher
from polytranslate.security.keyring import KeyRing
from polytranslate.telegram.auth import (
    ConnectionStatus,
    LoginError,
    LoginFailure,
    LoginService,
    LoginStep,
    QrChallenge,
)
from polytranslate.telegram.session_store import DbSessionStore
from polytranslate.telegram.telethon_client import telethon_factory

QR_ROUNDS: Final = 5  # QR codes shown before giving up
MIN_QR_WAIT_S: Final = 5.0

Ask = Callable[[str], str]
Say = Callable[[str], None]


def _print_qr(challenge: QrChallenge) -> None:
    print("Scan with Telegram: Settings > Devices > Link Desktop Device")
    segno.make(challenge.url, error="l").terminal(compact=True)


async def _until_accepted(
    op: Callable[[], Awaitable[LoginStep]], retry_on: LoginFailure, say: Say
) -> LoginStep:
    """Repeat one step while the user mistypes; the service ends the flow after 3 mistakes."""
    while True:
        try:
            return await op()
        except LoginError as exc:
            if exc.reason is not retry_on:
                raise
            say(f"{exc.reason.value}: try again")


async def _qr_login(
    service: LoginService, user_id: int, show_qr: Callable[[QrChallenge], None], say: Say
) -> LoginStep:
    challenge = await service.start_qr(user_id)
    for round_no in range(1, QR_ROUNDS + 1):
        show_qr(challenge)
        remaining = (challenge.expires_at - datetime.now(UTC)).total_seconds()
        try:
            return await service.wait_qr(user_id, max(MIN_QR_WAIT_S, remaining))
        except LoginError as exc:
            if exc.reason is not LoginFailure.QR_EXPIRED or round_no == QR_ROUNDS:
                raise
        say("QR code expired, showing a new one")
        challenge = await service.refresh_qr(user_id)
    raise LoginError(LoginFailure.QR_EXPIRED)  # pragma: no cover - the loop always returns/raises


async def _code_login(
    service: LoginService, user_id: int, ask: Ask, ask_secret: Ask, say: Say
) -> LoginStep:
    await service.start_code(user_id)
    await _until_accepted(
        lambda: service.submit_phone(user_id, ask("Phone number (with country code): ")),
        LoginFailure.INVALID_PHONE,
        say,
    )
    say("Telegram sent a login code to your Telegram app")
    return await _until_accepted(
        lambda: service.submit_code(user_id, ask_secret("Login code (hidden): ")),
        LoginFailure.INVALID_CODE,
        say,
    )


async def interactive_login(
    service: LoginService,
    user_id: int,
    method: str,
    *,
    ask: Ask = input,
    ask_secret: Ask = getpass.getpass,
    show_qr: Callable[[QrChallenge], None] = _print_qr,
    say: Say = print,
) -> None:
    """Drive one login to the end; raises :class:`LoginError` when it cannot finish."""
    if method == "qr":
        step = await _qr_login(service, user_id, show_qr, say)
    else:
        step = await _code_login(service, user_id, ask, ask_secret, say)
    if step is LoginStep.PASSWORD:
        say("This account has two-step verification")
        step = await _until_accepted(
            lambda: service.submit_password(user_id, ask_secret("2FA password (hidden): ")),
            LoginFailure.INVALID_PASSWORD,
            say,
        )
    if step is not LoginStep.DONE:  # pragma: no cover - the service only returns DONE here
        raise LoginError(LoginFailure.UNAVAILABLE)


def _error(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)


async def run(settings: Settings, command: str, *, tg_user_id: int, method: str = "qr") -> int:
    if settings.telegram_api_id is None or settings.telegram_api_hash is None:
        _error("TELEGRAM_API_ID and TELEGRAM_API_HASH are not set (put them in .env)")
        return 2
    try:
        ring = KeyRing.from_secret(settings.session_keys)
    except KeyRingError as exc:
        _error(str(exc))
        return 2

    engine = create_engine(settings, poolclass=NullPool)
    try:
        factory = create_session_factory(engine)
        async with system_scope(factory) as scope:
            await KeyRegistry(scope).sync(ring.versions, ring.active_version)
            user_id = (await UserDirectory(scope).get_or_create(tg_user_id)).id

        service = LoginService(
            telethon_factory(
                settings.telegram_api_id, settings.telegram_api_hash.get_secret_value()
            ),
            DbSessionStore(factory, SessionCipher(ring)),
        )
        try:
            return await _dispatch(service, command, user_id, method)
        except LoginError as exc:
            hint = f" (retry after {exc.retry_after_s}s)" if exc.retry_after_s else ""
            _error(f"{command} failed: {exc.reason.value}{hint}")
            return 1
        finally:
            await service.close()
    finally:
        await engine.dispose()


async def _dispatch(service: LoginService, command: str, user_id: int, method: str) -> int:
    if command == "login":
        await interactive_login(service, user_id, method)
        print("logged in: the session is stored encrypted")
        return 0
    if command == "status":
        status = await service.status(user_id)
        print(f"status: {status.value}")
        return 1 if status is ConnectionStatus.ERROR else 0
    result = await service.disconnect(user_id)
    print(
        f"disconnected: stored session deleted={result.had_session}, "
        f"logged out on Telegram={result.remote_logged_out}"
    )
    return 0
