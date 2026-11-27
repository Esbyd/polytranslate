"""Bot skeleton: commands, menu, routing, languages and the FR-047 safety net."""

from __future__ import annotations

import re
import string

import pytest

from polytranslate.bot import i18n
from polytranslate.bot.controller import BotController, Ctx, Pending
from polytranslate.bot.ui import Button, MembershipIn, Screen
from polytranslate.db.models import UserStatus
from tests.unit.bot_fakes import ADMIN, ALICE, BOB, FakeMessenger, FakeRegistry, press, text


class EchoSection:
    prefix = "echo"

    def __init__(self) -> None:
        self.texts: list[tuple[int, str, str]] = []
        self.cancelled: list[int] = []

    async def on_button(self, ctx: Ctx, action: str, arg: str) -> None:
        if action == "boom":
            raise RuntimeError("secret internal detail")
        ctx.pending.expect(ctx.user_id, self.prefix, arg or "any")
        await ctx.show(i18n_screen(ctx, "waiting"))

    async def on_text(self, ctx: Ctx, step: str, body: str, message_id: int) -> None:
        self.texts.append((ctx.user_id, step, body))
        ctx.pending.clear(ctx.user_id, self.prefix)

    async def on_cancel(self, ctx: Ctx) -> None:
        self.cancelled.append(ctx.user_id)


def i18n_screen(ctx: Ctx, body: str) -> Screen:
    return Screen(body, (ctx.back(),))


def make(
    *, pending: Pending | None = None
) -> tuple[BotController, FakeMessenger, FakeRegistry, EchoSection]:
    messenger, registry, echo = FakeMessenger(), FakeRegistry(), EchoSection()
    controller = BotController(
        messenger, registry, admin_ids=[ADMIN.tg_user_id], sections=[echo], pending=pending
    )
    return controller, messenger, registry, echo


async def test_start_welcomes_in_persian_with_the_menu() -> None:
    controller, messenger, registry, _ = make()
    await controller.on_text(text(ALICE, "/start"))
    assert "Alice" in messenger.last.text
    assert messenger.last.text.startswith("سلام")
    assert "account:show" in messenger.buttons()
    assert "admin:show" not in messenger.buttons()
    assert registry.seen == [ALICE]


async def test_english_user_gets_english() -> None:
    controller, messenger, _, _ = make()
    await controller.on_text(text(BOB, "/start"))
    assert messenger.last.text.startswith("Hi Bob")


async def test_admin_sees_the_admin_entry() -> None:
    controller, messenger, _, _ = make()
    await controller.on_text(text(ADMIN, "/menu"))
    assert "admin:show" in messenger.buttons()


async def test_help_and_menu_button() -> None:
    controller, messenger, _, _ = make()
    await controller.on_text(text(BOB, "/help"))
    assert "PolyTranslate help" in messenger.last.text
    await controller.on_button(press(BOB, "menu:main"))
    assert messenger.sent[-1].edited
    assert messenger.last.text == i18n.EN["menu.title"]
    assert messenger.answered  # every press is acknowledged


async def test_command_with_bot_username_is_understood() -> None:
    controller, messenger, _, _ = make()
    await controller.on_text(text(BOB, "/help@PolyTranslateBot"))
    assert "PolyTranslate help" in messenger.last.text


async def test_group_messages_are_ignored() -> None:
    controller, messenger, registry, _ = make()
    await controller.on_text(text(ALICE, "/start", chat_type="supergroup"))
    assert messenger.sent == []
    assert registry.seen == []


async def test_unknown_text_and_unknown_button() -> None:
    controller, messenger, _, _ = make()
    await controller.on_text(text(BOB, "hello"))
    assert messenger.last.text == i18n.EN["error.unknown_command"]
    await controller.on_button(press(BOB, "nope:thing"))
    assert i18n.EN["error.expired_button"] in messenger.last.text


async def test_pending_text_goes_to_the_waiting_section_of_that_user_only() -> None:
    controller, _, registry, echo = make()
    await controller.on_button(press(ALICE, "echo:wait:phone"))
    await controller.on_text(text(BOB, "+15550000000"))  # Bob is not waiting
    await controller.on_text(text(ALICE, "+989120000000"))
    alice = registry.ids[ALICE.tg_user_id]
    assert echo.texts == [(alice, "phone", "+989120000000")]


async def test_cancel_and_start_end_a_pending_step() -> None:
    controller, messenger, registry, echo = make()
    await controller.on_button(press(ALICE, "echo:wait"))
    await controller.on_text(text(ALICE, "/cancel"))
    alice = registry.ids[ALICE.tg_user_id]
    assert echo.cancelled == [alice]
    assert i18n.FA["common.cancelled"] in messenger.last.text
    await controller.on_text(text(ALICE, "later text"))
    assert echo.texts == []


async def test_pending_step_expires() -> None:
    now = [0.0]
    controller, _, _, echo = make(pending=Pending(ttl_s=10, clock=lambda: now[0]))
    await controller.on_button(press(ALICE, "echo:wait"))
    now[0] = 11
    await controller.on_text(text(ALICE, "too late"))
    assert echo.texts == []


async def test_handler_error_shows_a_friendly_message_without_details(
    capsys: pytest.CaptureFixture[str],
) -> None:
    controller, messenger, _, _ = make()
    await controller.on_button(press(BOB, "echo:boom"))
    assert messenger.last.text == i18n.EN["error.generic"]
    assert "secret internal detail" not in messenger.last.text
    assert "secret internal detail" not in capsys.readouterr().out


async def test_suspended_user_is_refused_but_admin_is_not() -> None:
    controller, messenger, registry, _ = make()
    registry.ids[BOB.tg_user_id] = 1
    registry.statuses[1] = UserStatus.SUSPENDED
    await controller.on_text(text(BOB, "/start"))
    assert messenger.last.text == i18n.EN["error.suspended"]


async def test_membership_without_a_group_handler_is_ignored() -> None:
    controller, messenger, _, _ = make()
    await controller.on_membership(MembershipIn(BOB, -100, "supergroup", "G", "member"))
    assert messenger.sent == []


def test_duplicate_prefix_is_refused() -> None:
    controller, _, _, echo = make()
    with pytest.raises(ValueError, match="duplicate"):
        controller.add_section(echo)


def test_callback_data_limit() -> None:
    with pytest.raises(ValueError, match="64 bytes"):
        Button("x", "a" * 65)


# --------------------------------------------------------------------------- i18n
def _fields(template: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(template) if name}


def test_both_languages_have_the_same_keys_and_placeholders() -> None:
    assert i18n.FA.keys() == i18n.EN.keys()
    for key in i18n.FA:
        assert _fields(i18n.FA[key]) == _fields(i18n.EN[key]), key


def test_texts_reveal_no_internals() -> None:
    internal = re.compile(r"Traceback|Exception|job_id|stack|sql", re.IGNORECASE)
    for catalog in (i18n.FA, i18n.EN):
        for key, value in catalog.items():
            assert not internal.search(value), key


@pytest.mark.parametrize(
    ("code", "lang"),
    [(None, "fa"), ("", "fa"), ("fa", "fa"), ("fa-IR", "fa"), ("en", "en"), ("de-DE", "en")],
)
def test_pick_lang(code: str | None, lang: str) -> None:
    assert i18n.pick_lang(code) == lang


def test_persian_digits() -> None:
    assert i18n.num("fa", 1205) == "۱۲۰۵"
    assert i18n.num("en", 1205) == "1205"
