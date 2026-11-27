"""Conversation logic of the bot (Phase 7, SRS section 8).

The controller turns :mod:`~polytranslate.bot.ui` events into screens. Each feature lives in a
:class:`Section` with its own callback prefix (``account:``, ``src:``, ...). Free text that a
section is waiting for (a phone number, a login code, a source link) is routed to that section
through :class:`Pending`, which is kept in memory only: one bot replica (ADR-0010).

Every handler runs inside :meth:`BotController._guard`: an unexpected exception is logged by
type only and the user gets a fixed, friendly message (FR-047). User input is never logged.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Final, Protocol

from polytranslate.bot.i18n import Lang, pick_lang, t
from polytranslate.bot.store import UserRegistry
from polytranslate.bot.ui import Button, ButtonIn, MembershipIn, Messenger, Screen, Sender, TextIn
from polytranslate.core.logging import get_logger
from polytranslate.db.models import UserStatus

log = get_logger("polytranslate.bot")

PENDING_TTL_S: Final = 600.0
PRIVATE: Final = "private"


@dataclass(slots=True)
class Ctx:
    """Everything a section needs to answer one event."""

    user_id: int
    sender: Sender
    chat_id: int
    lang: Lang
    is_admin: bool
    messenger: Messenger
    pending: Pending
    message_id: int | None = None  # the bot message a button belongs to (edited in place)

    def t(self, key: str, **values: object) -> str:
        return t(self.lang, key, **values)

    async def show(self, screen: Screen) -> None:
        """Replace the button's message, or send a new one for text input."""
        if self.message_id is not None:
            await self.messenger.edit(self.chat_id, self.message_id, screen)
        else:
            await self.messenger.send(self.chat_id, screen)

    async def say(self, screen: Screen) -> int:
        return await self.messenger.send(self.chat_id, screen)

    def back(self, data: str = "menu:main") -> tuple[Button, ...]:
        return (Button(self.t("common.back"), data),)


@dataclass(slots=True)
class _Wait:
    section: str
    step: str
    deadline: float


@dataclass(slots=True)
class Pending:
    """Which section waits for the user's next text, per internal user id."""

    ttl_s: float = PENDING_TTL_S
    clock: Callable[[], float] = time.monotonic
    _waits: dict[int, _Wait] = field(default_factory=dict)

    def expect(self, user_id: int, section: str, step: str) -> None:
        self._waits[user_id] = _Wait(section, step, self.clock() + self.ttl_s)

    def get(self, user_id: int) -> tuple[str, str] | None:
        wait = self._waits.get(user_id)
        if wait is None:
            return None
        if self.clock() >= wait.deadline:
            del self._waits[user_id]
            return None
        return wait.section, wait.step

    def clear(self, user_id: int, section: str | None = None) -> None:
        wait = self._waits.get(user_id)
        if wait is not None and (section is None or wait.section == section):
            del self._waits[user_id]


class Section(Protocol):
    prefix: str  # callback data prefix, without the colon

    async def on_button(self, ctx: Ctx, action: str, arg: str) -> None: ...

    async def on_text(self, ctx: Ctx, step: str, text: str, message_id: int) -> None: ...

    async def on_cancel(self, ctx: Ctx) -> None: ...


class GroupHandler(Protocol):
    """Receives the bot's membership changes in groups (destination registration)."""

    async def on_membership(self, ctx: Ctx, event: MembershipIn) -> None: ...


# Menu entries in display order: (text key, callback data, admins only).
MENU: Final[tuple[tuple[str, str, bool], ...]] = (
    ("menu.account", "account:show", False),
    ("menu.sources", "src:list", False),
    ("menu.destination", "dest:show", False),
    ("menu.settings", "set:show", False),
    ("menu.usage", "usage:show", False),
    ("menu.help", "menu:help", False),
    ("menu.delete", "del:ask", False),
    ("menu.admin", "admin:show", True),
)


def menu_screen(ctx: Ctx, *, text: str | None = None) -> Screen:
    entries = [Button(ctx.t(key), data) for key, data, admin in MENU if ctx.is_admin or not admin]
    rows = tuple(tuple(entries[i : i + 2]) for i in range(0, len(entries), 2))
    return Screen(text or ctx.t("menu.title"), rows)


class BotController:
    def __init__(
        self,
        messenger: Messenger,
        users: UserRegistry,
        *,
        admin_ids: Iterable[int] = (),
        sections: Iterable[Section] = (),
        group_handler: GroupHandler | None = None,
        pending: Pending | None = None,
    ) -> None:
        self._messenger = messenger
        self._users = users
        self._admins = frozenset(admin_ids)
        self._sections: dict[str, Section] = {}
        self._group = group_handler
        self.pending = pending or Pending()
        for section in sections:
            self.add_section(section)

    def add_section(self, section: Section) -> None:
        if section.prefix in self._sections or section.prefix == "menu":
            raise ValueError(f"duplicate section prefix: {section.prefix}")
        self._sections[section.prefix] = section

    # ------------------------------------------------------------------ events
    async def on_text(self, event: TextIn) -> None:
        if event.chat_type != PRIVATE:
            return  # the bot never chats inside groups
        await self._guard(event.sender, event.chat_id, None, lambda ctx: self._text(ctx, event))

    async def on_button(self, event: ButtonIn) -> None:
        async def run(ctx: Ctx) -> None:
            await self._messenger.answer(event.callback_id)
            await self._button(ctx, event.data)

        await self._guard(event.sender, event.chat_id, event.message_id, run)

    async def on_membership(self, event: MembershipIn) -> None:
        group = self._group
        if group is None:
            return
        # Answers about a group go to the person who added the bot, in private.
        await self._guard(
            event.sender,
            event.sender.tg_user_id,
            None,
            lambda ctx: group.on_membership(ctx, event),
        )

    # ------------------------------------------------------------------ routing
    async def _text(self, ctx: Ctx, event: TextIn) -> None:
        text = event.text.strip()
        command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text else ""
        if command in {"/start", "/menu"}:
            await self._cancel_pending(ctx)
            welcome = command == "/start"
            name = ctx.sender.first_name or ctx.sender.username or ""
            body = ctx.t("start.welcome", name=name) if welcome else None
            await ctx.say(menu_screen(ctx, text=body))
            return
        if command == "/help":
            await ctx.say(Screen(ctx.t("help.text"), (ctx.back(),)))
            return
        if command == "/cancel":
            await self._cancel_pending(ctx)
            await ctx.say(menu_screen(ctx, text=ctx.t("common.cancelled")))
            return
        waiting = self.pending.get(ctx.user_id)
        if waiting is not None and not command.startswith("/"):
            section = self._sections.get(waiting[0])
            if section is not None:
                await section.on_text(ctx, waiting[1], event.text, event.message_id)
                return
        await ctx.say(Screen(ctx.t("error.unknown_command")))

    async def _button(self, ctx: Ctx, data: str) -> None:
        prefix, _, rest = data.partition(":")
        action, _, arg = rest.partition(":")
        if prefix == "menu":
            await self._cancel_pending(ctx)
            if action == "help":
                await ctx.show(Screen(ctx.t("help.text"), (ctx.back(),)))
            else:
                await ctx.show(menu_screen(ctx))
            return
        section = self._sections.get(prefix)
        if section is None or not action:
            await ctx.show(menu_screen(ctx, text=ctx.t("error.expired_button")))
            return
        await section.on_button(ctx, action, arg)

    async def _cancel_pending(self, ctx: Ctx) -> None:
        waiting = self.pending.get(ctx.user_id)
        if waiting is None:
            return
        self.pending.clear(ctx.user_id)
        section = self._sections.get(waiting[0])
        if section is not None:
            await section.on_cancel(ctx)

    # ------------------------------------------------------------------ safety net
    async def _guard(
        self,
        sender: Sender,
        chat_id: int,
        message_id: int | None,
        handler: Callable[[Ctx], Awaitable[None]],
    ) -> None:
        lang = pick_lang(sender.language_code)
        try:
            registered = await self._users.register(sender)
            ctx = Ctx(
                user_id=registered.user_id,
                sender=sender,
                chat_id=chat_id,
                lang=lang,
                is_admin=sender.tg_user_id in self._admins,
                messenger=self._messenger,
                pending=self.pending,
                message_id=message_id,
            )
            if registered.status is not UserStatus.ACTIVE and not ctx.is_admin:
                await self._messenger.send(chat_id, Screen(t(lang, "error.suspended")))
                return
            await handler(ctx)
        except Exception as exc:  # noqa: BLE001 - FR-047: never show internals, never crash
            log.warning("bot_handler_failed", error=type(exc).__name__)
            await self._notify_failure(chat_id, lang)

    async def _notify_failure(self, chat_id: int, lang: Lang) -> None:
        try:
            await self._messenger.send(chat_id, Screen(t(lang, "error.generic")))
        except Exception as exc:  # noqa: BLE001 - nothing more we can do for this update
            log.warning("bot_error_reply_failed", error=type(exc).__name__)
