"""aiogram 3 adapter for the conversation bot (Phase 7, decision: long polling for v1).

Incoming updates become :mod:`~polytranslate.bot.ui` events for the controller; outgoing screens
become Bot API calls. Telegram errors are mapped with the Phase 6 :func:`map_error` and raised
``from None``, because an aiogram exception keeps the request (which holds message text).
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Final

from aiogram import Bot, Dispatcher, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    User,
)

from polytranslate.bot.controller import BotController
from polytranslate.bot.ui import ButtonIn, MembershipIn, Screen, Sender, TextIn
from polytranslate.core.logging import get_logger
from polytranslate.delivery.aiogram_bot import map_error

log = get_logger("polytranslate.bot.aiogram")

ALLOWED_UPDATES: Final = ("message", "callback_query", "my_chat_member")
_NOT_MODIFIED: Final = "message is not modified"


def _markup(screen: Screen) -> InlineKeyboardMarkup | None:
    if not screen.buttons:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=b.text, callback_data=b.data) for b in row]
            for row in screen.buttons
        ]
    )


class AiogramMessenger:
    def __init__(self, bot: Bot) -> None:
        self._bot = bot

    async def send(self, chat_id: int, screen: Screen) -> int:
        try:
            message = await self._bot.send_message(
                chat_id=chat_id, text=screen.text, reply_markup=_markup(screen)
            )
        except TelegramAPIError as exc:
            raise map_error(exc) from None
        return message.message_id

    async def edit(self, chat_id: int, message_id: int, screen: Screen) -> None:
        try:
            await self._bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=screen.text,
                reply_markup=_markup(screen),
            )
        except TelegramBadRequest as exc:
            if _NOT_MODIFIED in exc.message.lower():
                return  # the same screen again: nothing to do
            # A photo message (QR) or an old message cannot be edited: send a new one.
            await self.send(chat_id, screen)
        except TelegramAPIError as exc:
            raise map_error(exc) from None

    async def send_photo(self, chat_id: int, photo: bytes, screen: Screen) -> int:
        try:
            message = await self._bot.send_photo(
                chat_id=chat_id,
                photo=BufferedInputFile(photo, filename="login.png"),
                caption=screen.text,
                reply_markup=_markup(screen),
            )
        except TelegramAPIError as exc:
            raise map_error(exc) from None
        return message.message_id

    async def delete(self, chat_id: int, message_id: int) -> bool:
        try:
            return bool(await self._bot.delete_message(chat_id=chat_id, message_id=message_id))
        except TelegramAPIError:
            return False  # too old, or already gone

    async def answer(self, callback_id: str, text: str | None = None) -> None:
        with contextlib.suppress(TelegramAPIError):  # the button may be too old to answer
            await self._bot.answer_callback_query(callback_query_id=callback_id, text=text)


def _sender(user: User) -> Sender:
    return Sender(
        tg_user_id=user.id,
        username=user.username,
        first_name=user.first_name,
        language_code=user.language_code,
    )


def build_router(controller: BotController) -> Router:
    router = Router(name="polytranslate")

    @router.message()
    async def on_message(message: Message) -> None:
        if message.from_user is None or message.text is None or message.from_user.is_bot:
            return
        await controller.on_text(
            TextIn(
                sender=_sender(message.from_user),
                chat_id=message.chat.id,
                message_id=message.message_id,
                text=message.text,
                chat_type=str(message.chat.type),
            )
        )

    @router.callback_query()
    async def on_callback(query: CallbackQuery) -> None:
        if query.data is None or query.message is None:
            return
        await controller.on_button(
            ButtonIn(
                sender=_sender(query.from_user),
                chat_id=query.message.chat.id,
                message_id=query.message.message_id,
                data=query.data,
                callback_id=query.id,
            )
        )

    @router.my_chat_member()
    async def on_my_chat_member(update: ChatMemberUpdated) -> None:
        if update.from_user.is_bot:
            return
        await controller.on_membership(
            MembershipIn(
                sender=_sender(update.from_user),
                chat_id=update.chat.id,
                chat_type=str(update.chat.type),
                title=update.chat.title,
                status=str(update.new_chat_member.status),
            )
        )

    return router


async def run_polling(bot: Bot, controller: BotController, stop: asyncio.Event) -> None:
    """Long polling until ``stop`` is set (SIGTERM / SIGINT)."""
    dispatcher = Dispatcher()
    dispatcher.include_router(build_router(controller))
    polling = asyncio.create_task(
        dispatcher.start_polling(
            bot,
            handle_signals=False,
            close_bot_session=False,
            allowed_updates=list(ALLOWED_UPDATES),
        )
    )
    stopper = asyncio.create_task(stop.wait())
    try:
        done, _ = await asyncio.wait({polling, stopper}, return_when=asyncio.FIRST_COMPLETED)
        if polling in done:
            polling.result()  # polling ended on its own: surface the error
    finally:
        stopper.cancel()
        if not polling.done():
            with contextlib.suppress(RuntimeError):  # polling may not have started yet
                await dispatcher.stop_polling()
            with contextlib.suppress(asyncio.CancelledError):
                await polling
        log.info("bot_polling_stopped")
