"""Login flow tests with a fake Telegram (FR-004..FR-009). No network, no Telethon."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest
from structlog.testing import capture_logs

from polytranslate.telegram.auth import (
    AuthOutcome,
    ConnectionStatus,
    LoginError,
    LoginFailure,
    LoginService,
    LoginStep,
    QrChallenge,
    SessionInvalidError,
    normalize_code,
    normalize_phone,
)

# Built by concatenation so these test values never look like real credentials.
PHONE = "+98" + "9120000000"
CODE = "12" + "345"
SECOND_FACTOR = "test-" + "2fa-value"
SESSION = "fake-" + "session-string"
QR_URL = "tg://login?token=" + "fake-qr-token"


@dataclass
class FakeTelegram:
    """Shared server-side state for every fake client the factory creates."""

    needs_2fa: bool = False
    qr_result: str = "ok"  # "ok" | "timeout" | "2fa"
    authorized_sessions: set[str] = field(default_factory=lambda: {SESSION})
    fail_with: Exception | None = None
    logout_fails: bool = False
    clients: list[FakeClient] = field(default_factory=list)
    logged_out: list[str] = field(default_factory=list)


class FakeClient:
    def __init__(self, server: FakeTelegram, session: str | None) -> None:
        self.server = server
        self.session = session
        self.connected = False
        self.code_sent_to: str | None = None
        self.signed_in = False

    def _maybe_fail(self) -> None:
        if self.server.fail_with is not None:
            raise self.server.fail_with

    async def connect(self) -> None:
        self._maybe_fail()
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False

    async def is_authorized(self) -> bool:
        self._maybe_fail()
        if self.session not in self.server.authorized_sessions:
            raise SessionInvalidError("revoked")
        return True

    async def qr_challenge(self) -> QrChallenge:
        self._maybe_fail()
        return QrChallenge(url=QR_URL, expires_at=datetime.now(UTC) + timedelta(seconds=30))

    async def wait_qr(self, timeout_s: float) -> AuthOutcome:
        self._maybe_fail()
        if self.server.qr_result == "timeout":
            raise LoginError(LoginFailure.QR_EXPIRED)
        if self.server.qr_result == "2fa":
            return AuthOutcome.PASSWORD_NEEDED
        self.signed_in = True
        return AuthOutcome.AUTHORIZED

    async def send_code(self, phone: str) -> None:
        self._maybe_fail()
        self.code_sent_to = phone

    async def sign_in_code(self, code: str) -> AuthOutcome:
        self._maybe_fail()
        if code != CODE:
            raise LoginError(LoginFailure.INVALID_CODE)
        if self.server.needs_2fa:
            return AuthOutcome.PASSWORD_NEEDED
        self.signed_in = True
        return AuthOutcome.AUTHORIZED

    async def sign_in_password(self, value: str) -> None:
        self._maybe_fail()
        if value != SECOND_FACTOR:
            raise LoginError(LoginFailure.INVALID_PASSWORD)
        self.signed_in = True

    def export_session(self) -> tuple[str, int | None]:
        assert self.signed_in
        return SESSION, 4

    async def log_out(self) -> None:
        if self.server.logout_fails:
            raise ConnectionError("network down")
        assert self.session is not None
        self.server.logged_out.append(self.session)


class MemoryStore:
    def __init__(self) -> None:
        self.active: dict[int, str] = {}
        self.invalid: set[int] = set()
        self.dc: dict[int, int | None] = {}

    async def save(self, user_id: int, session: str, *, dc_id: int | None) -> None:
        self.active[user_id] = session
        self.dc[user_id] = dc_id
        self.invalid.discard(user_id)

    async def load(self, user_id: int) -> str | None:
        return self.active.get(user_id)

    async def purge(self, user_id: int) -> bool:
        had = user_id in self.active or user_id in self.invalid
        self.active.pop(user_id, None)
        self.invalid.discard(user_id)
        return had

    async def mark_invalid(self, user_id: int) -> None:
        if self.active.pop(user_id, None) is not None:
            self.invalid.add(user_id)

    async def needs_relogin(self, user_id: int) -> bool:
        return user_id in self.invalid


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@dataclass
class Env:
    server: FakeTelegram
    store: MemoryStore
    clock: Clock
    service: LoginService


@pytest.fixture
def env() -> Env:
    server = FakeTelegram()
    store = MemoryStore()
    clock = Clock()

    def factory(session: str | None) -> FakeClient:
        client = FakeClient(server, session)
        server.clients.append(client)
        return client

    service = LoginService(factory, store, flow_ttl_s=60, max_attempts=3, clock=clock)
    return Env(server=server, store=store, clock=clock, service=service)


# --------------------------------------------------------------------------- input parsing
@pytest.mark.parametrize(
    "raw",
    ["+98 912 000 0000", "0098-912-000-0000", "989120000000", "+۹۸۹۱۲۰۰۰۰۰۰۰", " +98(912)0000000 "],
)
def test_normalize_phone_accepts_common_formats(raw: str) -> None:
    assert normalize_phone(raw) == PHONE


@pytest.mark.parametrize("raw", ["", "+12", "+98912abc0000", "++989120000000", "+" + "1" * 16])
def test_normalize_phone_rejects_garbage(raw: str) -> None:
    with pytest.raises(LoginError) as info:
        normalize_phone(raw)
    assert info.value.reason is LoginFailure.INVALID_PHONE
    assert str(info.value) == "invalid_phone"  # no user input in the message


# Built from code points so the source has no ambiguous characters (ruff RUF001).
PERSIAN_CODE = " ".join(chr(0x06F1 + i) for i in range(5))  # "1 2 3 4 5" in Persian digits


@pytest.mark.parametrize("raw", ["1 2 3 4 5", "1-2-3-4-5", "12345", PERSIAN_CODE, "1.2.3.4.5"])
def test_normalize_code_accepts_separated_digits(raw: str) -> None:
    assert normalize_code(raw) == CODE


@pytest.mark.parametrize("raw", ["", "1234", "1234567", "12a45", "code 12345"])
def test_normalize_code_rejects_garbage(raw: str) -> None:
    with pytest.raises(LoginError) as info:
        normalize_code(raw)
    assert info.value.reason is LoginFailure.INVALID_CODE


# --------------------------------------------------------------------------- code login
async def test_code_login_stores_session_and_closes_flow(env: Env) -> None:
    await env.service.start_code(7)
    assert env.service.pending_step(7) is LoginStep.PHONE
    assert await env.service.submit_phone(7, "+98 912 000 0000") is LoginStep.CODE
    assert env.server.clients[0].code_sent_to == PHONE
    assert await env.service.submit_code(7, "1 2 3 4 5") is LoginStep.DONE

    assert env.store.active[7] == SESSION
    assert env.store.dc[7] == 4
    assert env.service.pending_step(7) is None
    assert not env.server.clients[0].connected


async def test_code_login_with_2fa(env: Env) -> None:
    env.server.needs_2fa = True
    await env.service.start_code(7)
    await env.service.submit_phone(7, PHONE)
    assert await env.service.submit_code(7, CODE) is LoginStep.PASSWORD

    with pytest.raises(LoginError) as info:
        await env.service.submit_password(7, "wrong-value")
    assert info.value.reason is LoginFailure.INVALID_PASSWORD
    assert env.service.pending_step(7) is LoginStep.PASSWORD  # one mistake keeps the flow

    assert await env.service.submit_password(7, SECOND_FACTOR) is LoginStep.DONE
    assert env.store.active[7] == SESSION


async def test_invalid_phone_keeps_flow_open(env: Env) -> None:
    await env.service.start_code(7)
    with pytest.raises(LoginError):
        await env.service.submit_phone(7, "not a phone")
    assert env.service.pending_step(7) is LoginStep.PHONE


async def test_too_many_wrong_codes_end_the_flow(env: Env) -> None:
    await env.service.start_code(7)
    await env.service.submit_phone(7, PHONE)
    for bad in ("11111", "22222"):
        with pytest.raises(LoginError) as info:
            await env.service.submit_code(7, bad)
        assert info.value.reason is LoginFailure.INVALID_CODE
    with pytest.raises(LoginError) as info:
        await env.service.submit_code(7, "abc")  # malformed input counts as an attempt too
    assert info.value.reason is LoginFailure.TOO_MANY_ATTEMPTS
    assert env.service.pending_step(7) is None
    assert not env.server.clients[0].connected
    assert 7 not in env.store.active


async def test_steps_must_follow_the_flow(env: Env) -> None:
    with pytest.raises(LoginError) as info:
        await env.service.submit_code(7, CODE)
    assert info.value.reason is LoginFailure.NO_FLOW

    await env.service.start_code(7)
    with pytest.raises(LoginError) as info:
        await env.service.submit_code(7, CODE)
    assert info.value.reason is LoginFailure.WRONG_STEP


async def test_flow_expires(env: Env) -> None:
    await env.service.start_code(7)
    env.clock.now += 61
    assert env.service.pending_step(7) is None
    with pytest.raises(LoginError) as info:
        await env.service.submit_phone(7, PHONE)
    assert info.value.reason is LoginFailure.NO_FLOW


async def test_flows_are_per_user(env: Env) -> None:
    await env.service.start_code(7)
    await env.service.start_qr(8)
    assert env.service.pending_step(7) is LoginStep.PHONE
    assert env.service.pending_step(8) is LoginStep.QR
    await env.service.cancel(7)
    assert env.service.pending_step(7) is None
    assert env.service.pending_step(8) is LoginStep.QR


async def test_restart_replaces_and_disconnects_old_flow(env: Env) -> None:
    await env.service.start_code(7)
    first = env.server.clients[0]
    await env.service.start_qr(7)
    assert not first.connected
    assert env.service.pending_step(7) is LoginStep.QR


async def test_flood_wait_ends_flow_with_retry_hint(env: Env) -> None:
    await env.service.start_code(7)
    env.server.fail_with = LoginError(LoginFailure.FLOOD_WAIT, retry_after_s=42)
    with pytest.raises(LoginError) as info:
        await env.service.submit_phone(7, PHONE)
    assert info.value.reason is LoginFailure.FLOOD_WAIT
    assert info.value.retry_after_s == 42
    assert env.service.pending_step(7) is None


async def test_unknown_library_error_is_hidden(env: Env) -> None:
    await env.service.start_code(7)
    env.server.fail_with = RuntimeError(f"request failed for {PHONE}")
    with capture_logs() as logs, pytest.raises(LoginError) as info:
        await env.service.submit_phone(7, PHONE)
    assert info.value.reason is LoginFailure.UNAVAILABLE
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__
    assert PHONE not in str(info.value) + repr(logs)
    assert env.service.pending_step(7) is None


async def test_secrets_never_reach_the_logs(env: Env) -> None:
    env.server.needs_2fa = True
    with capture_logs() as logs:
        await env.service.start_code(7)
        await env.service.submit_phone(7, PHONE)
        await env.service.submit_code(7, CODE)
        await env.service.submit_password(7, SECOND_FACTOR)
    text = repr(logs)
    assert {"telegram_login_started", "telegram_login_succeeded"} <= {e["event"] for e in logs}
    for secret in (PHONE, CODE, SECOND_FACTOR, SESSION):
        assert secret not in text


# --------------------------------------------------------------------------- QR login
async def test_qr_login(env: Env) -> None:
    challenge = await env.service.start_qr(7)
    assert challenge.url == QR_URL
    assert await env.service.wait_qr(7, timeout_s=1) is LoginStep.DONE
    assert env.store.active[7] == SESSION
    assert env.service.pending_step(7) is None


async def test_qr_timeout_keeps_flow_for_refresh(env: Env) -> None:
    env.server.qr_result = "timeout"
    await env.service.start_qr(7)
    with pytest.raises(LoginError) as info:
        await env.service.wait_qr(7, timeout_s=1)
    assert info.value.reason is LoginFailure.QR_EXPIRED
    assert env.service.pending_step(7) is LoginStep.QR

    await env.service.refresh_qr(7)
    env.server.qr_result = "ok"
    assert await env.service.wait_qr(7, timeout_s=1) is LoginStep.DONE


async def test_qr_login_with_2fa(env: Env) -> None:
    env.server.qr_result = "2fa"
    await env.service.start_qr(7)
    assert await env.service.wait_qr(7, timeout_s=1) is LoginStep.PASSWORD
    assert await env.service.submit_password(7, SECOND_FACTOR) is LoginStep.DONE


# --------------------------------------------------------------------------- status / disconnect
async def test_status_reports_each_state(env: Env) -> None:
    assert await env.service.status(7) is ConnectionStatus.NOT_CONNECTED

    await env.store.save(7, SESSION, dc_id=2)
    assert await env.service.status(7) is ConnectionStatus.CONNECTED

    env.server.authorized_sessions.clear()  # revoked from another device
    assert await env.service.status(7) is ConnectionStatus.NEEDS_RELOGIN
    assert 7 not in env.store.active
    assert await env.service.status(7) is ConnectionStatus.NEEDS_RELOGIN

    await env.store.save(7, SESSION, dc_id=2)
    env.server.fail_with = ConnectionError("network down")
    assert await env.service.status(7) is ConnectionStatus.ERROR
    assert env.store.active[7] == SESSION  # a network error does not invalidate the session
    assert all(not c.connected for c in env.server.clients)


async def test_disconnect_logs_out_and_purges(env: Env) -> None:
    await env.store.save(7, SESSION, dc_id=2)
    result = await env.service.disconnect(7)
    assert result.had_session
    assert result.remote_logged_out
    assert env.server.logged_out == [SESSION]
    assert await env.store.load(7) is None
    assert await env.service.status(7) is ConnectionStatus.NOT_CONNECTED


async def test_disconnect_purges_even_if_telegram_is_unreachable(env: Env) -> None:
    await env.store.save(7, SESSION, dc_id=2)
    env.server.logout_fails = True
    result = await env.service.disconnect(7)
    assert result.had_session
    assert not result.remote_logged_out
    assert await env.store.load(7) is None


async def test_disconnect_without_session_is_harmless(env: Env) -> None:
    result = await env.service.disconnect(7)
    assert not result.had_session
    assert not result.remote_logged_out


async def test_close_disconnects_all_flows(env: Env) -> None:
    await env.service.start_code(7)
    await env.service.start_qr(8)
    await env.service.close()
    assert all(not c.connected for c in env.server.clients)
    assert env.service.pending_step(7) is None
