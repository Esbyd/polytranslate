"""Telethon implementation of :class:`~polytranslate.telegram.auth.AuthClient` (ADR-0010).

Kept thin on purpose: the login rules live in :mod:`polytranslate.telegram.auth` and are tested
with fakes. This module only translates Telethon calls and exceptions. Library exceptions are
never chained (``from None``) because their messages can include the request that failed.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Final

from telethon import TelegramClient, errors
from telethon.sessions import StringSession
from telethon.tl.custom.qrlogin import QRLogin

from polytranslate import __version__
from polytranslate.telegram.auth import (
    AuthOutcome,
    ClientFactory,
    LoginError,
    LoginFailure,
    QrChallenge,
    SessionInvalidError,
)

DEVICE_MODEL: Final = "PolyTranslate"

_LOGIN_FAILURES: Final[tuple[tuple[type[Exception], LoginFailure], ...]] = (
    (errors.PhoneNumberInvalidError, LoginFailure.INVALID_PHONE),
    (errors.PhoneCodeInvalidError, LoginFailure.INVALID_CODE),
    (errors.PhoneCodeExpiredError, LoginFailure.CODE_EXPIRED),
    (errors.PasswordHashInvalidError, LoginFailure.INVALID_PASSWORD),
    (errors.PhoneNumberBannedError, LoginFailure.BANNED),
    (errors.UserDeactivatedBanError, LoginFailure.BANNED),
)
_SESSION_INVALID: Final = (errors.AuthKeyUnregisteredError, errors.SessionRevokedError)


@contextmanager
def _mapped() -> Iterator[None]:
    try:
        yield
    except errors.SessionPasswordNeededError:
        raise  # a normal login step, handled by the caller
    except errors.FloodWaitError as exc:
        raise LoginError(LoginFailure.FLOOD_WAIT, retry_after_s=int(exc.seconds)) from None
    except _SESSION_INVALID:
        raise SessionInvalidError("telegram rejected the session") from None
    except (TimeoutError, OSError, ConnectionError):
        raise LoginError(LoginFailure.UNAVAILABLE) from None
    except errors.RPCError as exc:
        for kind, failure in _LOGIN_FAILURES:
            if isinstance(exc, kind):
                raise LoginError(failure) from None
        raise LoginError(LoginFailure.UNAVAILABLE) from None


class TelethonAuthClient:
    def __init__(self, api_id: int, api_hash: str, session: str | None) -> None:
        self._client = TelegramClient(
            StringSession(session),
            api_id,
            api_hash,
            device_model=DEVICE_MODEL,
            app_version=__version__,
            receive_updates=True,  # needed for UpdateLoginToken during QR login
        )
        self._qr: QRLogin | None = None
        self._phone: str | None = None

    async def connect(self) -> None:
        with _mapped():
            await self._client.connect()

    async def disconnect(self) -> None:
        self._qr = None
        self._phone = None
        await self._client.disconnect()

    async def is_authorized(self) -> bool:
        with _mapped():
            return bool(await self._client.is_user_authorized())

    async def qr_challenge(self) -> QrChallenge:
        with _mapped():
            if self._qr is None:
                self._qr = await self._client.qr_login()
            else:
                await self._qr.recreate()
        return QrChallenge(url=self._qr.url, expires_at=self._qr.expires)

    async def wait_qr(self, timeout_s: float) -> AuthOutcome:
        if self._qr is None:
            raise LoginError(LoginFailure.WRONG_STEP)
        with _mapped():
            try:
                await self._qr.wait(timeout=timeout_s)
            except TimeoutError:
                # Not scanned in time; the caller may refresh the QR code and wait again.
                raise LoginError(LoginFailure.QR_EXPIRED) from None
            except errors.SessionPasswordNeededError:
                return AuthOutcome.PASSWORD_NEEDED
        return AuthOutcome.AUTHORIZED

    async def send_code(self, phone: str) -> None:
        with _mapped():
            await self._client.send_code_request(phone)
        self._phone = phone

    async def sign_in_code(self, code: str) -> AuthOutcome:
        if self._phone is None:
            raise LoginError(LoginFailure.WRONG_STEP)
        try:
            with _mapped():
                await self._client.sign_in(phone=self._phone, code=code)
        except errors.SessionPasswordNeededError:
            return AuthOutcome.PASSWORD_NEEDED
        return AuthOutcome.AUTHORIZED

    async def sign_in_password(self, password: str) -> None:
        with _mapped():
            await self._client.sign_in(password=password)

    def export_session(self) -> tuple[str, int | None]:
        session = self._client.session
        return str(session.save()), getattr(session, "dc_id", None)

    async def log_out(self) -> None:
        with _mapped():
            await self._client.log_out()


def telethon_factory(api_id: int, api_hash: str) -> ClientFactory:
    """Returns a :data:`~polytranslate.telegram.auth.ClientFactory` bound to the app credentials."""

    def factory(session: str | None) -> TelethonAuthClient:
        return TelethonAuthClient(api_id, api_hash, session)

    return factory
