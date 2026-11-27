"""The bot's boundary with Telegram (Phase 7).

The conversation logic (:mod:`polytranslate.bot.controller`) never touches aiogram. It receives
small, typed events and answers through :class:`Messenger`; the aiogram adapter
(:mod:`polytranslate.bot.aiogram_app`) translates both ways. Tests drive the controller with a
fake messenger.

Texts are sent without a parse mode, so nothing a user or a chat title contains is interpreted
as markup.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Protocol

# Telegram limits callback data to 64 bytes.
CALLBACK_MAX_BYTES: Final = 64


@dataclass(frozen=True, slots=True)
class Button:
    text: str
    data: str  # "<section>:<action>[:<arg>]"

    def __post_init__(self) -> None:
        if len(self.data.encode("utf-8")) > CALLBACK_MAX_BYTES:
            raise ValueError("callback data longer than 64 bytes")


@dataclass(frozen=True, slots=True)
class Screen:
    """One bot message: text plus rows of inline buttons."""

    text: str
    buttons: tuple[tuple[Button, ...], ...] = ()


@dataclass(frozen=True, slots=True)
class Sender:
    tg_user_id: int
    username: str | None = None
    first_name: str | None = None
    language_code: str | None = None


@dataclass(frozen=True, slots=True)
class TextIn:
    """A text message. ``chat_type`` is Telegram's: "private", "group", "supergroup", ..."""

    sender: Sender
    chat_id: int
    message_id: int
    text: str
    chat_type: str = "private"


@dataclass(frozen=True, slots=True)
class ButtonIn:
    """A press on an inline button."""

    sender: Sender
    chat_id: int
    message_id: int
    data: str
    callback_id: str


@dataclass(frozen=True, slots=True)
class MembershipIn:
    """The bot's own membership in a group changed (``my_chat_member``)."""

    sender: Sender  # who added or removed the bot
    chat_id: int
    chat_type: str
    title: str | None
    status: str  # the bot's new status: "member", "administrator", "left", "kicked", ...


class Messenger(Protocol):
    """Outgoing side. Failures raise :class:`~polytranslate.delivery.bot.DeliveryError`."""

    async def send(self, chat_id: int, screen: Screen) -> int: ...

    async def edit(self, chat_id: int, message_id: int, screen: Screen) -> None: ...

    async def send_photo(self, chat_id: int, photo: bytes, screen: Screen) -> int: ...

    async def delete(self, chat_id: int, message_id: int) -> bool: ...

    async def answer(self, callback_id: str, text: str | None = None) -> None: ...
