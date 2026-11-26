"""Telethon implementation of :class:`~polytranslate.listener.events.ListenerClient` (ADR-0011).

Thin on purpose: it only turns Telethon updates into :class:`ListenerEvent` values and maps
library errors. All listener rules live in :mod:`polytranslate.listener.worker`.
Library exceptions are never chained (``from None``): their text may contain request data.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC
from typing import Any, Final

from telethon import TelegramClient, errors, events, types, utils
from telethon.sessions import StringSession

from polytranslate import __version__
from polytranslate.db.models import ChatKind
from polytranslate.listener.events import (
    EventHandler,
    IncomingMessage,
    ListenerClientFactory,
    ListenerConnectionError,
    ListenerEvent,
    SourceRef,
)
from polytranslate.telegram.auth import SessionInvalidError

DEVICE_MODEL: Final = "PolyTranslate"
_SESSION_INVALID: Final = (
    errors.AuthKeyUnregisteredError,
    errors.SessionRevokedError,
    errors.UserDeactivatedBanError,
    errors.AuthKeyDuplicatedError,
)


@contextmanager
def _mapped() -> Iterator[None]:
    try:
        yield
    except _SESSION_INVALID:
        raise SessionInvalidError("telegram rejected the session") from None
    except errors.FloodWaitError as exc:
        raise ListenerConnectionError("flood wait", retry_after_s=int(exc.seconds)) from None
    except (TimeoutError, OSError, ConnectionError, errors.RPCError):
        raise ListenerConnectionError() from None


def _incoming(message: Any) -> IncomingMessage:
    date = message.date
    if date is not None and date.tzinfo is None:
        date = date.replace(tzinfo=UTC)
    return IncomingMessage(
        chat_id=int(message.chat_id),
        message_id=int(message.id),
        date=date,
        text=message.message or None,
        has_media=message.media is not None,
        grouped_id=message.grouped_id,
        is_forward=message.fwd_from is not None,
    )


def _input_peer(source: SourceRef) -> Any:
    real_id, peer_type = utils.resolve_id(source.tg_chat_id)
    if peer_type is types.PeerChannel and source.access_hash is not None:
        return types.InputPeerChannel(real_id, source.access_hash)
    if peer_type is types.PeerChat:
        return types.InputPeerChat(real_id)
    return source.tg_chat_id  # resolved from the session's entity cache


class TelethonListenerClient:
    def __init__(self, api_id: int, api_hash: str, session: str) -> None:
        self._client = TelegramClient(
            StringSession(session),
            api_id,
            api_hash,
            device_model=DEVICE_MODEL,
            app_version=__version__,
            receive_updates=True,
        )

    async def start(self, on_event: EventHandler) -> None:
        with _mapped():
            await self._client.connect()
            if not await self._client.is_user_authorized():
                raise SessionInvalidError("telegram rejected the session")

        async def new(event: Any) -> None:
            await on_event(ListenerEvent.new(_incoming(event.message)))

        async def edited(event: Any) -> None:
            await on_event(ListenerEvent.edited(_incoming(event.message)))

        async def deleted(event: Any) -> None:
            chat_id = int(event.chat_id) if event.chat_id is not None else None
            await on_event(ListenerEvent.deleted(chat_id, list(event.deleted_ids)))

        self._client.add_event_handler(new, events.NewMessage())
        self._client.add_event_handler(edited, events.MessageEdited())
        self._client.add_event_handler(deleted, events.MessageDeleted())

    async def history(self, source: SourceRef, *, limit: int) -> Sequence[IncomingMessage]:
        result: list[IncomingMessage] = []
        with _mapped():
            async for message in self._client.iter_messages(
                _input_peer(source), min_id=source.last_message_id, limit=limit, reverse=True
            ):
                if isinstance(message, types.Message):
                    result.append(_incoming(message))
        return result

    async def wait_disconnected(self) -> None:
        with _mapped():
            await self._client.disconnected

    async def stop(self) -> None:
        disconnect = self._client.disconnect()
        if asyncio.iscoroutine(disconnect):
            await disconnect


def telethon_listener_factory(api_id: int, api_hash: str) -> ListenerClientFactory:
    def factory(session: str) -> TelethonListenerClient:
        return TelethonListenerClient(api_id, api_hash, session)

    return factory


def chat_kind(entity: Any) -> ChatKind:
    """Classify a Telethon entity for ``source_chats.kind``."""
    if isinstance(entity, types.Channel):
        return ChatKind.SUPERGROUP if entity.megagroup else ChatKind.CHANNEL
    return ChatKind.GROUP
