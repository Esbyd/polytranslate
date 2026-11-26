"""The manual login command drives the login service to the end, with a fake Telegram."""

from __future__ import annotations

import pytest
from structlog.testing import capture_logs

from polytranslate.apps.telegram_cli import interactive_login
from polytranslate.telegram.auth import LoginError, LoginFailure, QrChallenge
from tests.unit.test_telegram_auth import CODE, PHONE, QR_URL, SECOND_FACTOR, SESSION, Env

pytest_plugins = ["tests.unit.test_telegram_auth"]  # reuses the ``env`` fixture


class Console:
    """Scripted answers; records everything shown to the user."""

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.shown: list[str] = []
        self.qr_shown = 0

    def ask(self, prompt: str) -> str:
        self.shown.append(prompt)
        return self.answers.pop(0)

    def say(self, text: str) -> None:
        self.shown.append(text)

    def show_qr(self, challenge: QrChallenge) -> None:
        assert challenge.url == QR_URL
        self.qr_shown += 1


async def _login(env: Env, method: str, console: Console) -> None:
    await interactive_login(
        env.service,
        7,
        method,
        ask=console.ask,
        ask_secret=console.ask,
        show_qr=console.show_qr,
        say=console.say,
    )


async def test_code_login_retries_mistakes_and_asks_for_2fa(env: Env) -> None:
    env.server.needs_2fa = True
    console = Console("not a phone", PHONE, "11111", CODE, "wrong", SECOND_FACTOR)
    with capture_logs() as logs:
        await _login(env, "code", console)
    assert env.store.active[7] == SESSION
    assert not console.answers
    shown = " ".join(console.shown) + repr(logs)
    for secret in (PHONE, CODE, SECOND_FACTOR, SESSION):
        assert secret not in shown


async def test_qr_login_shows_a_new_code_after_expiry(env: Env) -> None:
    env.server.qr_result = "timeout"
    with pytest.raises(LoginError) as info:
        await _login(env, "qr", Console())
    assert info.value.reason is LoginFailure.QR_EXPIRED

    env.server.qr_result = "ok"
    console = Console()
    await _login(env, "qr", console)
    assert console.qr_shown == 1
    assert env.store.active[7] == SESSION


async def test_too_many_wrong_codes_stop_the_command(env: Env) -> None:
    console = Console(PHONE, "11111", "22222", "33333")
    with pytest.raises(LoginError) as info:
        await _login(env, "code", console)
    assert info.value.reason is LoginFailure.TOO_MANY_ATTEMPTS
    assert 7 not in env.store.active
