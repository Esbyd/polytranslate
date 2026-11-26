"""Telegram account login, status and disconnect (FR-004..FR-009, decision P0-04, ADR-0010).

QR login is the primary method. The fallback is phone + code, where the user types the code with
separators (``1 2 3 4 5``) so Telegram does not expire it. 2FA is supported for both methods.

Secrets handled here (phone number, login code, 2FA password, session string) are never logged,
never stored outside the encrypted ``telegram_sessions`` table and never put into exception
messages: :class:`LoginError` only carries a :class:`LoginFailure` code.

The Telegram library sits behind :class:`AuthClient`, so the flow is tested with fakes and the
Telethon adapter (:mod:`polytranslate.telegram.telethon_client`) stays thin.
"""

from __future__ import annotations

import asyncio
import enum
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final, Protocol, TypeVar

from polytranslate.core.errors import PolyTranslateError
from polytranslate.core.logging import get_logger

log = get_logger(__name__)

T = TypeVar("T")

FLOW_TTL_S: Final = 600.0
MAX_ATTEMPTS: Final = 3
CODE_MIN_LEN: Final = 5
CODE_MAX_LEN: Final = 6


class LoginStep(enum.StrEnum):
    QR = "qr"  # waiting for the QR code to be scanned
    PHONE = "phone"  # waiting for the phone number
    CODE = "code"  # waiting for the login code
    PASSWORD = "password"  # noqa: S105 - a state name, not a secret
    DONE = "done"


class ConnectionStatus(enum.StrEnum):
    """FR-009."""

    NOT_CONNECTED = "not_connected"
    CONNECTED = "connected"
    NEEDS_RELOGIN = "needs_relogin"
    ERROR = "error"


class LoginFailure(enum.StrEnum):
    NO_FLOW = "no_flow"
    WRONG_STEP = "wrong_step"
    INVALID_PHONE = "invalid_phone"
    INVALID_CODE = "invalid_code"
    CODE_EXPIRED = "code_expired"
    INVALID_PASSWORD = "invalid_password"  # noqa: S105 - a state name, not a secret
    TOO_MANY_ATTEMPTS = "too_many_attempts"
    QR_EXPIRED = "qr_expired"
    FLOOD_WAIT = "flood_wait"
    BANNED = "banned"
    UNAVAILABLE = "unavailable"


# These end the login flow; the others let the user try the same step again.
_FATAL: Final = frozenset(
    {
        LoginFailure.CODE_EXPIRED,
        LoginFailure.TOO_MANY_ATTEMPTS,
        LoginFailure.QR_EXPIRED,
        LoginFailure.FLOOD_WAIT,
        LoginFailure.BANNED,
        LoginFailure.UNAVAILABLE,
    }
)


class LoginError(PolyTranslateError):
    """A login step failed. The message is only the failure code - never user input."""

    def __init__(self, reason: LoginFailure, *, retry_after_s: int | None = None) -> None:
        super().__init__(reason.value)
        self.reason = reason
        self.retry_after_s = retry_after_s


class SessionInvalidError(PolyTranslateError):
    """Telegram no longer accepts the stored session (revoked, unregistered, banned)."""


class AuthOutcome(enum.StrEnum):
    AUTHORIZED = "authorized"
    PASSWORD_NEEDED = "password_needed"  # noqa: S105 - a state name, not a secret


@dataclass(frozen=True, slots=True)
class QrChallenge:
    url: str  # tg://login?token=... - render it as a QR code, never log it
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class DisconnectResult:
    had_session: bool
    remote_logged_out: bool


class AuthClient(Protocol):
    """One MTProto client. Implementations raise :class:`LoginError` / :class:`SessionInvalidError`
    instead of library exceptions, without chaining them (library messages may echo requests)."""

    async def connect(self) -> None: ...
    async def disconnect(self) -> None: ...
    async def is_authorized(self) -> bool: ...
    async def qr_challenge(self) -> QrChallenge: ...
    async def wait_qr(self, timeout_s: float) -> AuthOutcome: ...
    async def send_code(self, phone: str) -> None: ...
    async def sign_in_code(self, code: str) -> AuthOutcome: ...
    async def sign_in_password(self, password: str) -> None: ...
    def export_session(self) -> tuple[str, int | None]: ...  # (session string, dc id)
    async def log_out(self) -> None: ...


# Builds a client from a stored session string, or a fresh one from ``None``.
ClientFactory = Callable[[str | None], AuthClient]


class SessionStore(Protocol):
    """Encrypted session storage for one user (see ``telegram.session_store``)."""

    async def save(self, user_id: int, session: str, *, dc_id: int | None) -> None: ...
    async def load(self, user_id: int) -> str | None: ...
    async def purge(self, user_id: int) -> bool: ...
    async def mark_invalid(self, user_id: int) -> None: ...
    async def needs_relogin(self, user_id: int) -> bool: ...


# --------------------------------------------------------------------------- input parsing
_PHONE_RE: Final = re.compile(r"\+[0-9]{7,15}")
_PHONE_SEPARATORS: Final = re.compile(r"[\s\-().]")


def normalize_phone(raw: str) -> str:
    """``+98 912 000 0000`` / ``0098...`` / Persian digits -> ``+989120000000``."""
    compact = _to_ascii_digits(_PHONE_SEPARATORS.sub("", raw.strip()))
    if compact.startswith("00"):
        compact = "+" + compact[2:]
    elif not compact.startswith("+"):
        compact = "+" + compact
    if not _PHONE_RE.fullmatch(compact):
        raise LoginError(LoginFailure.INVALID_PHONE)
    return compact


def normalize_code(raw: str) -> str:
    """``1 2 3 4 5`` / ``1-2-3-4-5`` / Persian digits -> ``12345``."""
    if any(not (ch.isdecimal() or ch.isspace() or ch in "-._,") for ch in raw):
        raise LoginError(LoginFailure.INVALID_CODE)
    digits = "".join(ch for ch in _to_ascii_digits(raw) if ch.isdigit())
    if not CODE_MIN_LEN <= len(digits) <= CODE_MAX_LEN:
        raise LoginError(LoginFailure.INVALID_CODE)
    return digits


def _to_ascii_digits(text: str) -> str:
    return "".join(str(int(ch)) if ch.isdecimal() else ch for ch in text)


# --------------------------------------------------------------------------- service
@dataclass(slots=True)
class _Flow:
    client: AuthClient
    step: LoginStep
    deadline: float
    attempts: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class LoginService:
    """Login flows in progress, keyed by internal user id.

    Flows live in this process's memory only (one bot replica, ADR-0010). Each flow holds a
    connected client and expires after ``flow_ttl_s``.
    """

    def __init__(
        self,
        factory: ClientFactory,
        store: SessionStore,
        *,
        flow_ttl_s: float = FLOW_TTL_S,
        max_attempts: int = MAX_ATTEMPTS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._factory = factory
        self._store = store
        self._ttl = flow_ttl_s
        self._max_attempts = max_attempts
        self._clock = clock
        self._flows: dict[int, _Flow] = {}

    # ----- queries
    def pending_step(self, user_id: int) -> LoginStep | None:
        flow = self._flows.get(user_id)
        if flow is None or self._clock() >= flow.deadline:
            return None
        return flow.step

    # ----- QR
    async def start_qr(self, user_id: int) -> QrChallenge:
        flow = await self._new_flow(user_id, LoginStep.QR)
        return await self._run(user_id, flow, flow.client.qr_challenge())

    async def refresh_qr(self, user_id: int) -> QrChallenge:
        flow = self._require(user_id, LoginStep.QR)
        return await self._run(user_id, flow, flow.client.qr_challenge())

    async def wait_qr(self, user_id: int, timeout_s: float) -> LoginStep:
        """Wait until the QR code is scanned. Returns ``DONE`` or ``PASSWORD``.

        Raises ``LoginError(QR_EXPIRED)`` on timeout; the flow stays open so the caller can
        :meth:`refresh_qr` and wait again.
        """
        flow = self._require(user_id, LoginStep.QR)
        try:
            outcome = await flow.client.wait_qr(timeout_s)
        except LoginError as exc:
            if exc.reason is not LoginFailure.QR_EXPIRED:
                await self._drop(user_id)
            raise
        except SessionInvalidError:
            await self._drop(user_id)
            raise LoginError(LoginFailure.UNAVAILABLE) from None
        return await self._advance(user_id, flow, outcome)

    # ----- phone + code
    async def start_code(self, user_id: int) -> None:
        await self._new_flow(user_id, LoginStep.PHONE)

    async def submit_phone(self, user_id: int, raw_phone: str) -> LoginStep:
        flow = self._require(user_id, LoginStep.PHONE)
        phone = normalize_phone(raw_phone)  # invalid input keeps the flow open
        async with flow.lock:
            await self._run(user_id, flow, flow.client.send_code(phone))
            flow.step = LoginStep.CODE
            flow.attempts = 0
        return flow.step

    async def submit_code(self, user_id: int, raw_code: str) -> LoginStep:
        flow = self._require(user_id, LoginStep.CODE)
        async with flow.lock:
            code = await self._attempt(user_id, flow, normalize_code, raw_code)
            outcome = await self._attempt_call(user_id, flow, flow.client.sign_in_code, code)
            return await self._advance(user_id, flow, outcome)

    # ----- 2FA
    async def submit_password(self, user_id: int, password: str) -> LoginStep:
        flow = self._require(user_id, LoginStep.PASSWORD)
        if not password:
            raise LoginError(LoginFailure.INVALID_PASSWORD)
        async with flow.lock:
            await self._attempt_call(user_id, flow, flow.client.sign_in_password, password)
            return await self._finish(user_id, flow)

    # ----- lifecycle
    async def cancel(self, user_id: int) -> bool:
        return await self._drop(user_id)

    async def close(self) -> None:
        for user_id in list(self._flows):
            await self._drop(user_id)

    async def status(self, user_id: int) -> ConnectionStatus:
        """FR-009: probe the stored session against Telegram."""
        session = await self._store.load(user_id)
        if session is None:
            if await self._store.needs_relogin(user_id):
                return ConnectionStatus.NEEDS_RELOGIN
            return ConnectionStatus.NOT_CONNECTED
        client = self._factory(session)
        try:
            await client.connect()
            authorized = await client.is_authorized()
        except SessionInvalidError:
            authorized = False
        except Exception as exc:  # noqa: BLE001 - a status probe must not crash the caller
            log.warning("telegram_status_probe_failed", user_id=user_id, error=type(exc).__name__)
            return ConnectionStatus.ERROR
        finally:
            await _quietly(client.disconnect())
        if not authorized:
            await self._store.mark_invalid(user_id)
            log.info("telegram_session_invalidated", user_id=user_id)
            return ConnectionStatus.NEEDS_RELOGIN
        return ConnectionStatus.CONNECTED

    async def disconnect(self, user_id: int) -> DisconnectResult:
        """FR-008: log out on Telegram (best effort), then delete the stored session."""
        await self._drop(user_id)
        session = await self._store.load(user_id)
        remote = False
        if session is not None:
            client = self._factory(session)
            try:
                await client.connect()
                await client.log_out()
                remote = True
            except Exception as exc:  # noqa: BLE001 - local purge must happen regardless
                log.warning("telegram_logout_failed", user_id=user_id, error=type(exc).__name__)
            finally:
                await _quietly(client.disconnect())
        had_session = await self._store.purge(user_id)
        log.info("telegram_disconnected", user_id=user_id, remote_logged_out=remote)
        return DisconnectResult(had_session=had_session, remote_logged_out=remote)

    # ----- internals
    async def _new_flow(self, user_id: int, step: LoginStep) -> _Flow:
        await self._drop(user_id)
        client = self._factory(None)
        flow = _Flow(client=client, step=step, deadline=self._clock() + self._ttl)
        self._flows[user_id] = flow
        await self._run(user_id, flow, client.connect())
        log.info("telegram_login_started", user_id=user_id, method=step.value)
        return flow

    def _require(self, user_id: int, step: LoginStep) -> _Flow:
        flow = self._flows.get(user_id)
        if flow is None or self._clock() >= flow.deadline:
            raise LoginError(LoginFailure.NO_FLOW)
        if flow.step is not step:
            raise LoginError(LoginFailure.WRONG_STEP)
        return flow

    async def _run(self, user_id: int, flow: _Flow, op: Awaitable[T]) -> T:
        """Await a client call; fatal failures end the flow."""
        try:
            return await op
        except LoginError as exc:
            if exc.reason in _FATAL:
                await self._drop(user_id, flow)
            raise
        except SessionInvalidError:
            await self._drop(user_id, flow)
            raise LoginError(LoginFailure.UNAVAILABLE) from None
        except Exception as exc:  # noqa: BLE001 - see below
            # Unknown library error: drop the flow and hide the original message.
            log.warning("telegram_login_error", user_id=user_id, error=type(exc).__name__)
            await self._drop(user_id, flow)
            raise LoginError(LoginFailure.UNAVAILABLE) from None

    async def _attempt(
        self, user_id: int, flow: _Flow, parse: Callable[[str], str], raw: str
    ) -> str:
        try:
            return parse(raw)
        except LoginError:
            await self._count_failure(user_id, flow)
            raise

    async def _attempt_call(
        self, user_id: int, flow: _Flow, call: Callable[[str], Awaitable[T]], value: str
    ) -> T:
        try:
            return await self._run(user_id, flow, call(value))
        except LoginError as exc:
            if exc.reason in (LoginFailure.INVALID_CODE, LoginFailure.INVALID_PASSWORD):
                await self._count_failure(user_id, flow)
            raise

    async def _count_failure(self, user_id: int, flow: _Flow) -> None:
        flow.attempts += 1
        if flow.attempts >= self._max_attempts:
            await self._drop(user_id, flow)
            raise LoginError(LoginFailure.TOO_MANY_ATTEMPTS)

    async def _advance(self, user_id: int, flow: _Flow, outcome: AuthOutcome) -> LoginStep:
        if outcome is AuthOutcome.PASSWORD_NEEDED:
            flow.step = LoginStep.PASSWORD
            flow.attempts = 0
            return flow.step
        return await self._finish(user_id, flow)

    async def _finish(self, user_id: int, flow: _Flow) -> LoginStep:
        session, dc_id = flow.client.export_session()
        try:
            await self._store.save(user_id, session, dc_id=dc_id)
        finally:
            del session
            await self._drop(user_id, flow)
        log.info("telegram_login_succeeded", user_id=user_id)
        return LoginStep.DONE

    async def _drop(self, user_id: int, flow: _Flow | None = None) -> bool:
        current = self._flows.get(user_id)
        if current is None or (flow is not None and current is not flow):
            return False
        del self._flows[user_id]
        await _quietly(current.client.disconnect())
        return True


async def _quietly(op: Awaitable[object]) -> None:
    try:
        await op
    except Exception as exc:  # noqa: BLE001 - cleanup must not mask the real outcome
        log.debug("telegram_cleanup_failed", error=type(exc).__name__)
