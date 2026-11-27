"""Listener event types and the Telegram client port (ADR-0011).

The listener logic only talks to :class:`ListenerClient`; the Telethon adapter lives in
:mod:`polytranslate.listener.telethon_listener`, so all rules are tested with fakes.
Chat ids are Telethon "marked" peer ids (``-100...`` for channels and supergroups).
"""

from __future__ import annotations

import enum
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from polytranslate.core.errors import PolyTranslateError
from polytranslate.db.models import ChatKind
from polytranslate.domain.media import MediaInfo


class ListenerConnectionError(PolyTranslateError):
    """Network trouble or a flood wait; the worker reconnects with backoff."""

    def __init__(self, message: str = "telegram connection lost", *, retry_after_s: int = 0):
        super().__init__(message)
        self.retry_after_s = retry_after_s


class EventKind(enum.StrEnum):
    NEW = "new"
    EDITED = "edited"
    DELETED = "deleted"


@dataclass(frozen=True, slots=True)
class IncomingMessage:
    chat_id: int
    message_id: int
    date: datetime
    text: str | None = None  # message text, or the caption of a media message
    has_media: bool = False
    grouped_id: int | None = None
    is_forward: bool = False
    # Phase 8: the photo/video/file metadata (None for text, link previews, polls, ...).
    media: MediaInfo | None = None
    # Telegram's per-message ``noforwards`` flag; a protected chat sets it on every message.
    is_protected: bool = False

    def __post_init__(self) -> None:
        if self.media is not None and not self.has_media:
            raise ValueError("a message with media metadata must have has_media=True")


@dataclass(frozen=True, slots=True)
class ListenerEvent:
    kind: EventKind
    message: IncomingMessage | None = None
    chat_id: int | None = None  # DELETED only; None for basic groups (Telegram omits it)
    message_ids: tuple[int, ...] = ()  # DELETED only

    @classmethod
    def new(cls, message: IncomingMessage) -> ListenerEvent:
        return cls(EventKind.NEW, message=message, chat_id=message.chat_id)

    @classmethod
    def edited(cls, message: IncomingMessage) -> ListenerEvent:
        return cls(EventKind.EDITED, message=message, chat_id=message.chat_id)

    @classmethod
    def deleted(cls, chat_id: int | None, message_ids: Sequence[int]) -> ListenerEvent:
        return cls(EventKind.DELETED, chat_id=chat_id, message_ids=tuple(message_ids))


@dataclass(frozen=True, slots=True)
class SourceRef:
    """An active source of one user, with its backfill cursor."""

    user_source_id: int
    tg_chat_id: int
    kind: ChatKind
    access_hash: int | None
    last_message_id: int


EventHandler = Callable[[ListenerEvent], Awaitable[None]]


class ListenerClient(Protocol):
    async def start(self, on_event: EventHandler) -> None:
        """Connect and deliver every update to ``on_event``."""

    async def history(self, source: SourceRef, *, limit: int) -> Sequence[IncomingMessage]:
        """Up to ``limit`` messages after ``source.last_message_id``, oldest first.

        Oldest first, so the cursor moves forward without gaps; a longer outage is caught up
        over several reconnects instead of skipping the middle (ADR-0011).
        """

    async def wait_disconnected(self) -> None:
        """Return (or raise) once the connection is gone for good."""

    async def download(self, source: SourceRef, message_id: int) -> AsyncIterator[bytes] | None:
        """The media file of one message as chunks; None when the message or media is gone.

        Phase 8 (FR-036). Network trouble raises :class:`ListenerConnectionError`, as above.
        """

    async def stop(self) -> None: ...


ListenerClientFactory = Callable[[str], ListenerClient]  # Telethon session string -> client
