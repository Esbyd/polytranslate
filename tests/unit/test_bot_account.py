"""Account section of the bot (SRS 8.3): QR and code login, 2FA, status, disconnect.

The real :class:`LoginService` runs against the fake Telegram from ``test_telegram_auth``, so
these tests cover the bot screens and the login rules together. No network, no Telethon.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest
from structlog.testing import capture_logs

from polytranslate.bot import account as account_mod
from polytranslate.bot import i18n
from polytranslate.bot.account import AccountSection, qr_png
from polytranslate.bot.controller import BotController
from polytranslate.telegram.auth import AuthOutcome, LoginError, LoginFailure, LoginService
from tests.unit.bot_fakes import ALICE, BOB, FakeMessenger, FakeRegistry, press, text
from tests.unit.test_telegram_auth import (
    CODE,
    PHONE,
    SECOND_FACTOR,
    SESSION,
    FakeClient,
    FakeTelegram,
    MemoryStore,
)

EN = i18n.EN
SPACED_CODE = " ".join(CODE)


class HangingClient(FakeClient):
    """A QR code that is never scanned: the wait only ends by timeout or cancellation."""

    async def wait_qr(self, timeout_s: float) -> AuthOutcome:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


@dataclass
class Env:
    controller: BotController
    messenger: FakeMessenger
    registry: FakeRegistry
    server: FakeTelegram
    store: MemoryStore
    login: LoginService
    section: AccountSection

    def uid(self, sender: object) -> int:
        return self.registry.ids[sender.tg_user_id]  # type: ignore[attr-defined]

    def photos(self) -> list[int]:
        return [s.message_id for s in self.messenger.sent if s.photo is not None]

    def deleted_ids(self) -> set[int]:
        return {message_id for _, message_id in self.messenger.deleted}


def make(client_cls: type[FakeClient] = FakeClient, **section_kw: object) -> Env:
    server, store = FakeTelegram(), MemoryStore()

    def factory(session: str | None) -> FakeClient:
        client = client_cls(server, session)
        server.clients.append(client)
        return client

    login = LoginService(factory, store)
    section = AccountSection(login, render_qr=lambda url: b"png:" + url.encode(), **section_kw)  # type: ignore[arg-type]
    messenger, registry = FakeMessenger(), FakeRegistry()
    controller = BotController(messenger, registry, sections=[section])
    return Env(controller, messenger, registry, server, store, login, section)


async def _until(condition: object, rounds: int = 50) -> None:
    for _ in range(rounds):
        if condition():  # type: ignore[operator]
            return
        await asyncio.sleep(0)
    raise AssertionError("condition not reached")


# --------------------------------------------------------------------------- status
async def test_status_not_connected_offers_both_login_methods() -> None:
    env = make()
    await env.controller.on_button(press(BOB, "account:show"))
    assert env.messenger.last.text == EN["account.status.not_connected"]
    assert {"account:qr", "account:code", "menu:main"} <= set(env.messenger.buttons())


async def test_status_connected_offers_disconnect() -> None:
    env = make()
    await env.controller.on_text(text(BOB, "/start"))
    env.store.active[env.uid(BOB)] = SESSION
    await env.controller.on_button(press(BOB, "account:show"))
    assert env.messenger.last.text == EN["account.status.connected"]
    assert "account:logout_ask" in env.messenger.buttons()


async def test_status_revoked_session_asks_for_relogin() -> None:
    env = make()
    await env.controller.on_text(text(BOB, "/start"))
    env.store.active[env.uid(BOB)] = "revoked-" + "session"
    await env.controller.on_button(press(BOB, "account:show"))
    assert env.messenger.last.text == EN["account.status.needs_relogin"]
    assert "account:qr" in env.messenger.buttons()


# --------------------------------------------------------------------------- phone + code
async def test_code_login_deletes_every_secret_message() -> None:
    env = make()
    with capture_logs() as logs:
        await env.controller.on_button(press(BOB, "account:code"))
        assert env.messenger.last.text == EN["account.phone.ask"]
        phone_msg = text(BOB, PHONE)
        await env.controller.on_text(phone_msg)
        assert env.messenger.last.text == EN["account.code.ask"]
        code_msg = text(BOB, SPACED_CODE)
        await env.controller.on_text(code_msg)
    assert env.messenger.last.text == EN["account.done"]
    assert env.store.active[env.uid(BOB)] == SESSION
    assert {phone_msg.message_id, code_msg.message_id} <= env.deleted_ids()
    assert env.controller.pending.get(env.uid(BOB)) is None
    # The code prompt itself shows "1 2 3 4 5" as an example, which equals the fake code; only
    # look at texts that are not fixed catalogue strings.
    catalogue = set(EN.values())
    echoed = [t for t in env.messenger.texts() if t not in catalogue]
    for secret in (PHONE, CODE, SPACED_CODE):
        assert not any(secret in t for t in echoed)
        assert secret not in str(logs)


async def test_code_login_with_second_factor() -> None:
    env = make()
    env.server.needs_2fa = True
    await env.controller.on_button(press(BOB, "account:code"))
    await env.controller.on_text(text(BOB, PHONE))
    await env.controller.on_text(text(BOB, SPACED_CODE))
    assert env.messenger.last.text == EN["account.second_factor.ask"]
    with capture_logs() as logs:
        secret_msg = text(BOB, SECOND_FACTOR)
        await env.controller.on_text(secret_msg)
    assert env.messenger.last.text == EN["account.done"]
    assert secret_msg.message_id in env.deleted_ids()
    assert SECOND_FACTOR not in str(logs)
    assert not any(SECOND_FACTOR in t for t in env.messenger.texts())


async def test_invalid_phone_asks_again_without_echoing_it() -> None:
    env = make()
    await env.controller.on_button(press(BOB, "account:code"))
    await env.controller.on_text(text(BOB, "not-a-number"))
    assert env.messenger.last.text.startswith(EN["login.err.invalid_phone"])
    assert "not-a-number" not in env.messenger.last.text
    await env.controller.on_text(text(BOB, PHONE))  # the flow is still open
    assert env.messenger.last.text == EN["account.code.ask"]


async def test_three_wrong_codes_end_the_flow() -> None:
    env = make()
    await env.controller.on_button(press(BOB, "account:code"))
    await env.controller.on_text(text(BOB, PHONE))
    await env.controller.on_text(text(BOB, "9 9 9 9 9"))
    await env.controller.on_text(text(BOB, "9 9 9 9 8"))
    assert env.messenger.last.text.startswith(EN["login.err.invalid_code"])
    await env.controller.on_text(text(BOB, "9 9 9 9 7"))
    assert env.messenger.last.text == EN["login.err.too_many_attempts"]
    assert env.login.pending_step(env.uid(BOB)) is None
    assert env.controller.pending.get(env.uid(BOB)) is None


async def test_flood_wait_says_how_long_to_wait() -> None:
    env = make()
    env.server.fail_with = LoginError(LoginFailure.FLOOD_WAIT, retry_after_s=125)
    await env.controller.on_button(press(BOB, "account:code"))
    assert env.messenger.last.text == EN["login.err.flood_wait_for"].format(minutes=3)


async def test_flood_wait_in_persian_uses_persian_digits() -> None:
    env = make()
    env.server.fail_with = LoginError(LoginFailure.FLOOD_WAIT, retry_after_s=125)
    await env.controller.on_button(press(ALICE, "account:code"))
    assert env.messenger.last.text == i18n.FA["login.err.flood_wait_for"].format(minutes="۳")


async def test_unknown_library_error_is_shown_as_unavailable() -> None:
    env = make()
    env.server.fail_with = RuntimeError("internal detail with a number " + PHONE)
    await env.controller.on_button(press(BOB, "account:code"))
    assert env.messenger.last.text == EN["login.err.unavailable"]
    assert not any(PHONE in t for t in env.messenger.texts())


async def test_cancel_during_code_login_drops_the_flow() -> None:
    env = make()
    await env.controller.on_button(press(BOB, "account:code"))
    await env.controller.on_text(text(BOB, "/cancel"))
    assert env.login.pending_step(env.uid(BOB)) is None
    assert all(not c.connected for c in env.server.clients)


async def test_cancel_button_drops_the_flow() -> None:
    env = make()
    await env.controller.on_button(press(BOB, "account:code"))
    await env.controller.on_button(press(BOB, "account:cancel"))
    assert env.messenger.last.text == EN["common.cancelled"]
    assert env.login.pending_step(env.uid(BOB)) is None


# --------------------------------------------------------------------------- QR
async def test_qr_login_sends_the_code_and_deletes_it_after_scan() -> None:
    env = make()
    await env.controller.on_button(press(BOB, "account:qr"))
    await env.section.settle()
    photos = env.photos()
    assert len(photos) == 1
    assert set(photos) <= env.deleted_ids()  # the login token does not stay in the chat
    assert env.messenger.last.text == EN["account.done"]
    assert env.store.active[env.uid(BOB)] == SESSION
    assert env.section.running == 0


async def test_qr_login_with_second_factor() -> None:
    env = make()
    env.server.qr_result = "2fa"
    await env.controller.on_button(press(BOB, "account:qr"))
    await env.section.settle()
    assert env.messenger.last.text == EN["account.second_factor.ask"]
    await env.controller.on_text(text(BOB, SECOND_FACTOR))
    assert env.messenger.last.text == EN["account.done"]


async def test_qr_that_keeps_expiring_gives_up_after_the_last_round() -> None:
    env = make()
    env.server.qr_result = "timeout"
    await env.controller.on_button(press(BOB, "account:qr"))
    await env.section.settle()
    photos = env.photos()
    assert len(photos) == account_mod.QR_ROUNDS
    assert set(photos) <= env.deleted_ids()
    assert env.messenger.last.text == EN["login.err.qr_expired"]
    assert env.login.pending_step(env.uid(BOB)) is None
    assert env.controller.pending.get(env.uid(BOB)) is None


async def test_qr_wait_is_bounded_even_if_telegram_never_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(account_mod, "MIN_QR_WAIT_S", 0.01)
    monkeypatch.setattr(account_mod, "MAX_QR_WAIT_S", 0.01)
    monkeypatch.setattr(account_mod, "QR_GRACE_S", 0.01)
    monkeypatch.setattr(account_mod, "QR_ROUNDS", 2)
    env = make(HangingClient)
    await env.controller.on_button(press(BOB, "account:qr"))
    await asyncio.wait_for(env.section.settle(), timeout=5)
    assert len(env.photos()) == 2
    assert set(env.photos()) <= env.deleted_ids()
    assert env.messenger.last.text == EN["login.err.qr_expired"]
    assert env.login.pending_step(env.uid(BOB)) is None


async def test_cancel_stops_the_qr_wait_and_deletes_the_code() -> None:
    env = make(HangingClient)
    await env.controller.on_button(press(BOB, "account:qr"))
    await _until(env.photos)
    assert env.section.running == 1
    await env.controller.on_text(text(BOB, "/cancel"))
    assert env.section.running == 0
    assert set(env.photos()) <= env.deleted_ids()
    assert env.login.pending_step(env.uid(BOB)) is None


async def test_text_during_qr_wait_is_not_treated_as_a_secret() -> None:
    env = make(HangingClient)
    await env.controller.on_button(press(BOB, "account:qr"))
    await _until(env.photos)
    message = text(BOB, "hello?")
    await env.controller.on_text(message)
    assert env.messenger.last.text == EN["account.qr.waiting"]
    assert message.message_id not in env.deleted_ids()
    await env.section.aclose()


async def test_switching_to_code_login_stops_the_qr_wait() -> None:
    env = make(HangingClient)
    await env.controller.on_button(press(BOB, "account:qr"))
    await _until(env.photos)
    await env.controller.on_button(press(BOB, "account:code"))
    assert env.section.running == 0
    assert set(env.photos()) <= env.deleted_ids()
    assert env.messenger.last.text == EN["account.phone.ask"]


async def test_a_new_qr_login_replaces_the_old_one() -> None:
    env = make(HangingClient)
    await env.controller.on_button(press(BOB, "account:qr"))
    await _until(lambda: len(env.photos()) == 1)
    await env.controller.on_button(press(BOB, "account:qr"))
    await _until(lambda: len(env.photos()) == 2)
    assert env.section.running == 1
    assert env.photos()[0] in env.deleted_ids()
    await env.section.aclose()
    assert env.section.running == 0
    assert set(env.photos()) <= env.deleted_ids()


async def test_users_do_not_share_login_flows() -> None:
    env = make(HangingClient)
    await env.controller.on_button(press(ALICE, "account:qr"))
    await env.controller.on_button(press(BOB, "account:qr"))
    await _until(lambda: len(env.photos()) == 2)
    await env.controller.on_text(text(ALICE, "/cancel"))
    assert env.section.running == 1  # Bob's login is untouched
    assert env.login.pending_step(env.uid(BOB)) is not None
    await env.section.aclose()


async def test_unexpected_error_in_the_qr_task_is_contained() -> None:
    env = make()

    def broken(url: str) -> bytes:
        raise ValueError("render failed for " + url)

    env.section._render_qr = broken  # inject a failure inside the task
    with capture_logs() as logs:
        await env.controller.on_button(press(BOB, "account:qr"))
        await env.section.settle()
    assert env.messenger.last.text == EN["error.generic"]
    assert "tg://" not in str(logs)
    assert env.login.pending_step(env.uid(BOB)) is None


def test_qr_png_is_a_png_image() -> None:
    assert qr_png("tg://login?x=1").startswith(b"\x89PNG\r\n\x1a\n")


# --------------------------------------------------------------------------- disconnect
async def test_disconnect_asks_first_then_logs_out_everywhere() -> None:
    env = make()
    await env.controller.on_text(text(BOB, "/start"))
    env.store.active[env.uid(BOB)] = SESSION
    await env.controller.on_button(press(BOB, "account:logout_ask"))
    assert env.messenger.last.text == EN["account.logout.ask"]
    assert env.server.logged_out == []  # nothing happens before the confirmation
    await env.controller.on_button(press(BOB, "account:logout"))
    assert env.messenger.last.text == EN["account.logout.done"]
    assert env.server.logged_out == [SESSION]
    assert env.uid(BOB) not in env.store.active


async def test_disconnect_when_telegram_is_unreachable_still_purges_locally() -> None:
    env = make()
    await env.controller.on_text(text(BOB, "/start"))
    env.store.active[env.uid(BOB)] = SESSION
    env.server.logout_fails = True
    await env.controller.on_button(press(BOB, "account:logout"))
    assert env.messenger.last.text == EN["account.logout.done_local"]
    assert env.uid(BOB) not in env.store.active


async def test_disconnect_without_a_session() -> None:
    env = make()
    await env.controller.on_button(press(BOB, "account:logout"))
    assert env.messenger.last.text == EN["account.logout.none"]


async def test_unknown_account_action_is_an_expired_button() -> None:
    env = make()
    await env.controller.on_button(press(BOB, "account:nope"))
    assert env.messenger.last.text == EN["error.expired_button"]
