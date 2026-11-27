"""Fakes shared by the bot tests: a recording messenger and an in-memory user registry."""

from __future__ import annotations

from dataclasses import dataclass, field

from polytranslate.bot.store import Registered
from polytranslate.bot.ui import ButtonIn, Screen, Sender, TextIn
from polytranslate.db.models import UserStatus


@dataclass(slots=True)
class Sent:
    chat_id: int
    screen: Screen
    message_id: int
    photo: bytes | None = None
    edited: bool = False


@dataclass(slots=True)
class FakeMessenger:
    sent: list[Sent] = field(default_factory=list)
    deleted: list[tuple[int, int]] = field(default_factory=list)
    answered: list[str] = field(default_factory=list)
    next_id: int = 500

    def _new_id(self) -> int:
        self.next_id += 1
        return self.next_id

    async def send(self, chat_id: int, screen: Screen) -> int:
        message_id = self._new_id()
        self.sent.append(Sent(chat_id, screen, message_id))
        return message_id

    async def edit(self, chat_id: int, message_id: int, screen: Screen) -> None:
        self.sent.append(Sent(chat_id, screen, message_id, edited=True))

    async def send_photo(self, chat_id: int, photo: bytes, screen: Screen) -> int:
        message_id = self._new_id()
        self.sent.append(Sent(chat_id, screen, message_id, photo=photo))
        return message_id

    async def delete(self, chat_id: int, message_id: int) -> bool:
        self.deleted.append((chat_id, message_id))
        return True

    async def answer(self, callback_id: str, text: str | None = None) -> None:
        self.answered.append(callback_id)

    # ----- helpers for assertions
    @property
    def last(self) -> Screen:
        return self.sent[-1].screen

    def buttons(self) -> list[str]:
        return [b.data for row in self.last.buttons for b in row]

    def texts(self) -> list[str]:
        return [s.screen.text for s in self.sent]


@dataclass(slots=True)
class FakeRegistry:
    """tg user id -> internal id, starting at 1 in order of first contact."""

    ids: dict[int, int] = field(default_factory=dict)
    statuses: dict[int, UserStatus] = field(default_factory=dict)
    seen: list[Sender] = field(default_factory=list)

    async def register(self, sender: Sender) -> Registered:
        self.seen.append(sender)
        user_id = self.ids.setdefault(sender.tg_user_id, len(self.ids) + 1)
        return Registered(user_id, self.statuses.get(user_id, UserStatus.ACTIVE))


ALICE = Sender(tg_user_id=1111, username="alice", first_name="Alice", language_code="fa")
BOB = Sender(tg_user_id=2222, username="bob", first_name="Bob", language_code="en-US")
ADMIN = Sender(tg_user_id=9999, username="root", first_name="Admin", language_code="en")

_counter = {"msg": 0, "cb": 0}


def text(sender: Sender, body: str, *, chat_type: str = "private") -> TextIn:
    _counter["msg"] += 1
    return TextIn(sender, sender.tg_user_id, _counter["msg"], body, chat_type)


def press(sender: Sender, data: str, *, message_id: int = 77) -> ButtonIn:
    _counter["cb"] += 1
    return ButtonIn(sender, sender.tg_user_id, message_id, data, f"cb{_counter['cb']}")
