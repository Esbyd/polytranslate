"""aiogram 3 adapter for :class:`~polytranslate.delivery.bot.BotApi` (SRS: aiogram for Bot API).

Telegram exceptions are translated by :func:`map_error` and re-raised ``from None``: an aiogram
exception keeps the request object, and a send request contains the message text, so it must
never reach a log or a traceback.
"""

from __future__ import annotations

from collections.abc import Awaitable, Sequence
from typing import Final

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.types import (
    ChatFullInfo,
    ChatMemberAdministrator,
    ChatMemberOwner,
    ChatMemberRestricted,
    FSInputFile,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    ReplyParameters,
)

from polytranslate.delivery import bot as api
from polytranslate.delivery.bot import ChatState, DeliveryError, MediaUpload, MemberStatus
from polytranslate.domain.media import MediaKind

type MediaGroupItem = InputMediaPhoto | InputMediaVideo | InputMediaDocument

# Lower-case fragments of Bot API error descriptions.
_PHRASES: Final[tuple[tuple[str, tuple[str, ...]], ...]] = (
    (api.TOPIC_MISSING, ("message thread not found", "topic_deleted", "topic_id_invalid")),
    (api.TOPIC_CLOSED, ("topic_closed",)),
    (api.NOT_FORUM, ("not a forum", "chat_not_forum", "forum is disabled")),
    (
        api.MISSING_RIGHTS,
        (
            "not enough rights",
            "have no rights",
            "chat_write_forbidden",
            "chat_admin_required",
            "need administrator rights",
            "right_forbidden",
        ),
    ),
    (api.CHAT_NOT_FOUND, ("chat not found",)),
)
# Phase 8: send rights for media are separate from text rights in Telegram groups.
_MEDIA_FORBIDDEN: Final = (
    "send_media_forbidden",
    "chat_send_photos_forbidden",
    "chat_send_videos_forbidden",
    "chat_send_docs_forbidden",
    "chat_send_media_forbidden",
    "not enough rights to send photos",
    "not enough rights to send videos",
    "not enough rights to send documents",
    "not enough rights to send media",
)
_MEDIA_REJECTED: Final = (
    "photo_invalid_dimensions",
    "photo_save_file_invalid",
    "image_process_failed",
    "wrong file identifier",
    "wrong type of the web page content",
    "failed to get http url content",
    "file must be non-empty",
    "video_content_type_invalid",
    "media_empty",
    "media_invalid",
)
_UPLOAD_TIMEOUT_S: Final = 300  # a 50 MB upload takes far longer than a text send


def map_error(exc: TelegramAPIError) -> DeliveryError:  # noqa: PLR0911 - a flat lookup table
    if isinstance(exc, TelegramRetryAfter):
        return DeliveryError(api.FLOOD, retryable=True, retry_after_s=float(exc.retry_after))
    if isinstance(exc, TelegramMigrateToChat):
        return DeliveryError(
            api.CHAT_MIGRATED, retryable=True, migrate_to_chat_id=exc.migrate_to_chat_id
        )
    if isinstance(exc, TelegramEntityTooLarge):  # a TelegramNetworkError subclass: check first
        return DeliveryError(api.TOO_LARGE, retryable=False)
    if isinstance(exc, TelegramNetworkError):
        return DeliveryError(api.NETWORK, retryable=True)
    if isinstance(exc, TelegramServerError):
        return DeliveryError(api.SERVER, retryable=True)
    if isinstance(exc, TelegramUnauthorizedError):
        return DeliveryError(api.UNAUTHORIZED, retryable=True)
    description = exc.message.lower()
    for code, phrases in _PHRASES:
        if any(phrase in description for phrase in phrases):
            return DeliveryError(code, retryable=False)
    if isinstance(exc, TelegramForbiddenError):  # kicked, or not a member any more
        return DeliveryError(api.BOT_REMOVED, retryable=False)
    if isinstance(exc, TelegramNotFound):
        return DeliveryError(api.CHAT_NOT_FOUND, retryable=False)
    return DeliveryError(api.BAD_REQUEST, retryable=False)


async def _call[T](request: Awaitable[T]) -> T:
    try:
        return await request
    except TelegramAPIError as exc:
        raise map_error(exc) from None


def map_media_error(exc: TelegramAPIError) -> DeliveryError:
    """Like :func:`map_error`, plus the refusals that only concern the uploaded files: the
    worker then sends the translation as text instead (Phase 8)."""
    description = exc.message.lower()
    if not isinstance(exc, TelegramRetryAfter | TelegramNetworkError | TelegramServerError):
        if any(phrase in description for phrase in _MEDIA_FORBIDDEN):
            return DeliveryError(api.MEDIA_FORBIDDEN, retryable=False)
        if any(phrase in description for phrase in _MEDIA_REJECTED):
            return DeliveryError(api.MEDIA_REJECTED, retryable=False)
    return map_error(exc)


async def _call_media[T](request: Awaitable[T]) -> T:
    try:
        return await request
    except TelegramAPIError as exc:
        raise map_media_error(exc) from None
    except FileNotFoundError:
        raise DeliveryError(api.MEDIA_MISSING, retryable=False) from None


def _input_file(item: MediaUpload) -> FSInputFile:
    return FSInputFile(item.path, filename=item.file_name or None)


def _album_item(item: MediaUpload, caption: str | None) -> MediaGroupItem:
    media = _input_file(item)
    if item.kind is MediaKind.PHOTO:
        return InputMediaPhoto(media=media, caption=caption)
    if item.kind is MediaKind.VIDEO:
        return InputMediaVideo(media=media, caption=caption, supports_streaming=True)
    return InputMediaDocument(media=media, caption=caption)


def _can_send(chat: ChatFullInfo, member: object) -> bool:
    if isinstance(member, ChatMemberOwner | ChatMemberAdministrator):
        return True
    if isinstance(member, ChatMemberRestricted):
        return bool(member.can_send_messages)
    permissions = chat.permissions
    return permissions is None or permissions.can_send_messages is not False


def _can_manage_topics(chat: ChatFullInfo, member: object) -> bool:
    if isinstance(member, ChatMemberOwner):
        return True
    if isinstance(member, ChatMemberAdministrator | ChatMemberRestricted):
        return bool(member.can_manage_topics)
    permissions = chat.permissions
    return permissions is not None and bool(permissions.can_manage_topics)


class AiogramBot:
    def __init__(
        self, token: str, *, session: BaseSession | None = None, timeout_s: float = 30.0
    ) -> None:
        self._bot = Bot(token, session=session or AiohttpSession(timeout=timeout_s))

    @property
    def client(self) -> Bot:
        """The underlying aiogram bot, shared with the conversation bot (Phase 7)."""
        return self._bot

    async def send_text(
        self, chat_id: int, text: str, *, topic_id: int | None = None, reply_to: int | None = None
    ) -> int:
        reply = (
            None
            if reply_to is None
            else ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)
        )
        message = await _call(
            self._bot.send_message(
                chat_id=chat_id, text=text, message_thread_id=topic_id, reply_parameters=reply
            )
        )
        return message.message_id

    async def send_media(
        self,
        chat_id: int,
        items: Sequence[MediaUpload],
        *,
        caption: str | None = None,
        topic_id: int | None = None,
        reply_to: int | None = None,
    ) -> int:
        if not items:
            raise ValueError("send_media needs at least one item")
        reply = (
            None
            if reply_to is None
            else ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)
        )
        timeout = _UPLOAD_TIMEOUT_S
        if len(items) > 1:
            messages = await _call_media(
                self._bot.send_media_group(
                    chat_id=chat_id,
                    media=[
                        _album_item(item, caption if n == 0 else None)
                        for n, item in enumerate(items)
                    ],
                    message_thread_id=topic_id,
                    reply_parameters=reply, request_timeout=timeout,
                )
            )  # fmt: skip
            return messages[0].message_id
        item = items[0]
        media = _input_file(item)
        if item.kind is MediaKind.PHOTO:
            sent = await _call_media(
                self._bot.send_photo(
                    chat_id=chat_id, photo=media, caption=caption, message_thread_id=topic_id,
                    reply_parameters=reply, request_timeout=timeout,
                )
            )  # fmt: skip
        elif item.kind is MediaKind.VIDEO:
            sent = await _call_media(
                self._bot.send_video(
                    chat_id=chat_id, video=media, caption=caption, supports_streaming=True,
                    message_thread_id=topic_id, reply_parameters=reply, request_timeout=timeout,
                )
            )  # fmt: skip
        else:
            sent = await _call_media(
                self._bot.send_document(
                    chat_id=chat_id, document=media, caption=caption, message_thread_id=topic_id,
                    reply_parameters=reply, request_timeout=timeout,
                )
            )  # fmt: skip
        return sent.message_id

    async def create_topic(self, chat_id: int, name: str) -> int:
        topic = await _call(self._bot.create_forum_topic(chat_id=chat_id, name=name))
        return topic.message_thread_id

    async def rename_topic(self, chat_id: int, topic_id: int, name: str) -> None:
        await _call(
            self._bot.edit_forum_topic(chat_id=chat_id, message_thread_id=topic_id, name=name)
        )

    async def inspect_chat(self, chat_id: int) -> ChatState:
        chat = await _call(self._bot.get_chat(chat_id=chat_id))
        member = await _call(self._bot.get_chat_member(chat_id=chat_id, user_id=self._bot.id))
        return ChatState(
            chat_type=str(chat.type),
            title=chat.title,
            is_forum=bool(chat.is_forum),
            member_status=MemberStatus(str(member.status)),
            can_send=_can_send(chat, member),
            can_manage_topics=_can_manage_topics(chat, member),
        )

    async def aclose(self) -> None:
        await self._bot.session.close()
