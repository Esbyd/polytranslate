"""Live delivery smoke test against the real Telegram Bot API (Phase 6 exit criterion).

    docker compose -f compose.yaml -f compose.dev.yaml run --rm tools \
        python -m polytranslate.apps.delivery_smoke --chat <group id>

Needs ``BOT_TOKEN`` and a test group the bot is a member of. To find the group id, add the
bot to the group (or send a message there) and run with ``--list-chats``.

No database is used here; the database path is covered by the integration tests. The real
:class:`DeliveryWorker` and :class:`AiogramBot` run against an in-memory store. It:

1. checks the group (bot rights, forum, topic rights),
2. delivers a short text; a forum gets one topic named after the source,
3. redelivers the same job: nothing is sent twice,
4. delivers a long text, split into numbered parts Telegram accepts,
5. delivers a correction that replies to the original,
6. in a forum: renames the source (the topic is renamed) and deletes the topic (a new one is
   created on the next delivery),
7. sends to an unknown chat, which must map to a permanent error.

Every text is a test string. Exit code 0 only if every check passed. The messages and topics
left in the group are safe to delete.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Final

from polytranslate.core.config import get_settings
from polytranslate.db.models import BotStatus, ChatKind, DeliveryStatus, OutboxStatus
from polytranslate.delivery import bot as api
from polytranslate.delivery.bot import BotApi, ChatState, DeliveryError, MediaUpload
from polytranslate.delivery.destinations import CheckResult, check_destination
from polytranslate.delivery.ratelimit import SendLimiter
from polytranslate.delivery.render import TEXT_LIMIT, SourceInfo
from polytranslate.delivery.worker import (
    DeliveryConfig,
    DeliveryContext,
    DeliveryJobRef,
    DeliveryWorker,
    DestinationRef,
    TopicRef,
)
from polytranslate.jobs import kinds
from polytranslate.jobs.outcome import JobOutcome

if TYPE_CHECKING:
    from aiogram import Bot
    from aiogram.client.session.middlewares.base import NextRequestMiddlewareType
    from aiogram.methods import Response, TelegramMethod

USER: Final = 1
DESTINATION: Final = 1
SOURCE: Final = 1
UNKNOWN_CHAT: Final = -1009999999999
TITLE: Final = "PolyTranslate smoke source"
TITLE_RENAMED: Final = "PolyTranslate smoke source (renamed)"
SHORT: Final = "PolyTranslate smoke: a short translation."
CORRECTED: Final = "PolyTranslate smoke: the corrected translation."
AFTER_RENAME: Final = "PolyTranslate smoke: after the source was renamed."
AFTER_DELETE: Final = "PolyTranslate smoke: after the topic was deleted."
_EMOJI_PARAGRAPH: Final = 3
LONG: Final = "\n\n".join(
    f"Paragraph {n}. "
    + ("🌍 " * 40 if n == _EMOJI_PARAGRAPH else "")
    + "PolyTranslate smoke sentence. " * 60
    for n in range(1, 9)
)  # ~15k characters with some astral emoji: 4+ parts
_FINISHED: Final = frozenset({DeliveryStatus.SENT, DeliveryStatus.FAILED, DeliveryStatus.SKIPPED})
_PERMANENT: Final = frozenset({api.CHAT_NOT_FOUND, api.BOT_REMOVED})
MIN_LONG_PARTS: Final = 4
TOPICS_AFTER_RECREATE: Final = 2


@dataclass
class Report:
    results: list[bool] = field(default_factory=list)

    def check(self, name: str, ok: bool, detail: object = "") -> bool:
        self.results.append(ok)
        print(
            f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if not ok else ""), flush=True
        )
        return ok

    @staticmethod
    def skip(name: str, why: str) -> None:
        print(f"[SKIP] {name} - {why}", flush=True)

    @property
    def ok(self) -> bool:
        return bool(self.results) and all(self.results)


@dataclass(frozen=True, slots=True)
class Item:
    text: str
    title: str
    is_correction: bool = False
    reply_to: int | None = None


@dataclass
class MemoryStore:
    """One user, one source and one destination group, kept in memory."""

    chat_id: int
    bot_status: BotStatus = BotStatus.PENDING
    is_forum: bool = False
    can_manage_topics: bool = False
    topic: TopicRef | None = None
    items: dict[int, Item] = field(default_factory=dict)
    jobs: dict[int, OutboxStatus] = field(default_factory=dict)
    parts: dict[tuple[int, int], tuple[DeliveryStatus, int | None, str | None]] = field(
        default_factory=dict
    )
    job_errors: list[str] = field(default_factory=list)

    def add(self, item: Item) -> int:
        """Queue one translation; the job id is the translation id."""
        translation_id = len(self.items) + 1
        self.items[translation_id] = item
        self.jobs[translation_id] = OutboxStatus.DISPATCHED
        return translation_id

    def sent(self, translation_id: int) -> list[int]:
        return [
            message_id
            for (tid, _), (status, message_id, _) in sorted(self.parts.items())
            if tid == translation_id and status is DeliveryStatus.SENT and message_id is not None
        ]

    def errors(self, translation_id: int) -> list[str]:
        own = [e for (tid, _), (_, _, e) in self.parts.items() if tid == translation_id and e]
        return own + self.job_errors

    async def load_job(self, job_id: int) -> DeliveryJobRef | None:
        status = self.jobs.get(job_id)
        if status is None:
            return None
        return DeliveryJobRef(
            job_id=job_id,
            kind=kinds.DELIVER_TRANSLATION,
            status=status,
            attempts=1,
            user_id=USER,
            translation_id=job_id,
        )

    async def load_context(self, user_id: int, translation_id: int) -> DeliveryContext | None:
        item = self.items.get(translation_id)
        if item is None:
            return None
        finished = frozenset(
            part
            for (tid, part), (status, _, _) in self.parts.items()
            if tid == translation_id and status in _FINISHED
        )
        destination = DestinationRef(
            destination_id=DESTINATION,
            tg_chat_id=self.chat_id,
            bot_status=self.bot_status,
            is_forum=self.is_forum,
            can_manage_topics=self.can_manage_topics,
            topic=self.topic,
            finished_parts=finished,
            reply_to=item.reply_to,
        )
        return DeliveryContext(
            user_id=USER,
            translation_id=translation_id,
            user_source_id=SOURCE,
            lang="en",
            text=item.text,
            is_deleted=False,
            is_correction=item.is_correction,
            has_media=False,
            tg_message_id=1,
            source=SourceInfo(
                tg_chat_id=self.chat_id,
                kind=ChatKind.SUPERGROUP,
                title=item.title,
                username=None,
                is_protected=False,
            ),
            destinations=(destination,),
        )

    async def save_check(self, user_id: int, destination_id: int, result: CheckResult) -> None:
        self.bot_status = result.bot_status
        self.is_forum = result.is_forum
        self.can_manage_topics = result.can_manage_topics

    async def update_destination(
        self,
        user_id: int,
        destination_id: int,
        *,
        bot_status: BotStatus | None = None,
        is_forum: bool | None = None,
        can_manage_topics: bool | None = None,
        tg_chat_id: int | None = None,
    ) -> bool:
        if bot_status is not None:
            self.bot_status = bot_status
        if is_forum is not None:
            self.is_forum = is_forum
        if can_manage_topics is not None:
            self.can_manage_topics = can_manage_topics
        if tg_chat_id is not None:
            self.chat_id = tg_chat_id
        return True

    async def save_topic(
        self,
        user_id: int,
        destination_id: int,
        user_source_id: int,
        *,
        tg_topic_id: int,
        name: str,
        replaces: int | None,
    ) -> int:
        if replaces is None and self.topic is not None:
            return self.topic.tg_topic_id
        self.topic = TopicRef(tg_topic_id, name)
        return tg_topic_id

    async def save_topic_name(
        self, user_id: int, destination_id: int, user_source_id: int, name: str
    ) -> None:
        if self.topic is not None:
            self.topic = replace(self.topic, name=name)

    async def save_part(
        self,
        user_id: int,
        translation_id: int,
        destination_id: int,
        part_no: int,
        *,
        status: DeliveryStatus,
        tg_message_id: int | None = None,
        tg_topic_id: int | None = None,
        error_code: str | None = None,
    ) -> None:
        key = (translation_id, part_no)
        old = self.parts.get(key)
        if old is not None and old[0] is DeliveryStatus.SENT:
            return
        self.parts[key] = (status, tg_message_id, error_code)

    async def complete_job(self, job_id: int) -> bool:
        self.jobs[job_id] = OutboxStatus.DONE
        return True

    async def retry_job(self, job_id: int, *, delay_s: float, error_code: str) -> bool:
        self.jobs[job_id] = OutboxStatus.PENDING
        self.job_errors.append(f"retry:{error_code}")
        return True

    async def fail_job(self, job_id: int, *, error_code: str) -> bool:
        self.jobs[job_id] = OutboxStatus.FAILED
        self.job_errors.append(f"fail:{error_code}")
        return True


class ReplyRecorder:
    """aiogram request middleware: which message each sent message replies to, per Telegram.

    The adapter sends replies with ``allow_sending_without_reply``, so Telegram drops a reply it
    cannot make without an error. Only the returned message shows whether the reply was made.
    """

    def __init__(self) -> None:
        self.replies: dict[int, int | None] = {}

    async def __call__[T](
        self, make_request: NextRequestMiddlewareType[T], bot: Bot, method: TelegramMethod[T]
    ) -> Response[T]:
        from aiogram.methods import SendMessage  # noqa: PLC0415
        from aiogram.types import Message  # noqa: PLC0415

        response = await make_request(bot, method)
        # Despite the Response[T] annotation, aiogram's session hands back the result itself.
        result: object = response
        if isinstance(method, SendMessage) and isinstance(result, Message):
            parent = result.reply_to_message
            self.replies[result.message_id] = None if parent is None else parent.message_id
        return response


class CountingBot:
    """Passes every call to the real bot and counts the successful ones."""

    def __init__(self, inner: BotApi, replies: ReplyRecorder | None = None) -> None:
        self._inner = inner
        self.replies = replies or ReplyRecorder()
        self.sends = 0
        self.created = 0
        self.renamed = 0

    async def send_text(
        self, chat_id: int, text: str, *, topic_id: int | None = None, reply_to: int | None = None
    ) -> int:
        message_id = await self._inner.send_text(
            chat_id, text, topic_id=topic_id, reply_to=reply_to
        )
        self.sends += 1
        return message_id

    async def send_media(
        self,
        chat_id: int,
        items: Sequence[MediaUpload],
        *,
        caption: str | None = None,
        topic_id: int | None = None,
        reply_to: int | None = None,
    ) -> int:
        message_id = await self._inner.send_media(
            chat_id, items, caption=caption, topic_id=topic_id, reply_to=reply_to
        )
        self.sends += 1
        return message_id

    async def create_topic(self, chat_id: int, name: str) -> int:
        topic_id = await self._inner.create_topic(chat_id, name)
        self.created += 1
        return topic_id

    async def rename_topic(self, chat_id: int, topic_id: int, name: str) -> None:
        await self._inner.rename_topic(chat_id, topic_id, name)
        self.renamed += 1

    async def inspect_chat(self, chat_id: int) -> ChatState:
        return await self._inner.inspect_chat(chat_id)

    async def aclose(self) -> None:
        await self._inner.aclose()


async def _deliver(
    report: Report, store: MemoryStore, worker: DeliveryWorker, name: str, item: Item
) -> int:
    translation_id = store.add(item)
    outcome = await worker.handle(translation_id)
    report.check(
        name,
        outcome is JobOutcome.DONE and bool(store.sent(translation_id)),
        f"outcome={outcome.value} errors={store.errors(translation_id)}",
    )
    return translation_id


async def _delete_topic(token: str, chat_id: int, topic_id: int) -> str | None:
    """None when the topic was deleted, else why not (the bot may lack the right)."""
    from aiogram import Bot  # noqa: PLC0415
    from aiogram.exceptions import TelegramAPIError  # noqa: PLC0415

    bot = Bot(token)
    try:
        await bot.delete_forum_topic(chat_id=chat_id, message_thread_id=topic_id)
    except TelegramAPIError as exc:
        return exc.message
    finally:
        await bot.session.close()
    return None


async def _forum_steps(
    report: Report, store: MemoryStore, bot: CountingBot, worker: DeliveryWorker, token: str
) -> None:
    await _deliver(
        report, store, worker, "renamed source delivered", Item(AFTER_RENAME, TITLE_RENAMED)
    )
    report.check(
        "topic renamed, not recreated",
        bot.renamed == 1 and bot.created == 1 and store.topic is not None
        and store.topic.name == TITLE_RENAMED,
        f"renamed={bot.renamed} created={bot.created} topic={store.topic}",
    )  # fmt: skip
    if store.topic is None:
        return
    old_topic = store.topic.tg_topic_id
    why = await _delete_topic(token, store.chat_id, old_topic)
    if why is not None:
        report.skip("deleted topic is recreated", f"could not delete the topic: {why}")
        return
    await _deliver(
        report,
        store,
        worker,
        "delivered after the topic was deleted",
        Item(AFTER_DELETE, TITLE_RENAMED),
    )
    report.check(
        "a new topic replaced the deleted one",
        bot.created == TOPICS_AFTER_RECREATE
        and store.topic is not None
        and store.topic.tg_topic_id != old_topic,
        f"created={bot.created} topic={store.topic}",
    )


async def _steps(
    report: Report, store: MemoryStore, bot: CountingBot, worker: DeliveryWorker, token: str
) -> None:
    check = await check_destination(bot, store.chat_id)
    if not report.check("bot can post in the group", check.bot_status is BotStatus.OK, check):
        return
    forum = check.is_forum and check.can_manage_topics
    print(f"       forum={check.is_forum} can_manage_topics={check.can_manage_topics}", flush=True)

    first = await _deliver(report, store, worker, "short text delivered", Item(SHORT, TITLE))
    if forum:
        report.check(
            "forum: one topic named after the source",
            bot.created == 1 and store.topic is not None and store.topic.name == TITLE,
            f"created={bot.created} topic={store.topic}",
        )
    else:
        report.check("plain group: no topic", bot.created == 0 and store.topic is None)

    store.jobs[first] = OutboxStatus.DISPATCHED  # the broker delivered the job again
    before = bot.sends
    outcome = await worker.handle(first)
    report.check("redelivered job sends nothing twice", bot.sends == before, outcome.value)
    outcome = await worker.handle(first)
    report.check("finished job is left alone", outcome is JobOutcome.ALREADY_FINISHED, outcome)

    long_id = await _deliver(report, store, worker, "long text delivered", Item(LONG, TITLE))
    count = len(store.sent(long_id))
    report.check(
        f"long text split into numbered parts (limit {TEXT_LIMIT})",
        count >= MIN_LONG_PARTS,
        f"parts={count}",
    )

    original = store.sent(first)[0] if store.sent(first) else None
    item = Item(CORRECTED, TITLE, is_correction=True, reply_to=original)
    correction = await _deliver(report, store, worker, "correction delivered", item)
    sent = store.sent(correction)
    replied_to = bot.replies.replies.get(sent[0]) if sent else None
    report.check(
        "correction replies to the short text",
        original is not None and replied_to == original,
        f"original={original} replied_to={replied_to}",
    )

    if forum:
        await _forum_steps(report, store, bot, worker, token)
    else:
        report.skip("topic rename and recreate", "the group is not a forum the bot can manage")

    try:
        await bot.send_text(UNKNOWN_CHAT, SHORT)
    except DeliveryError as exc:
        report.check(
            "unknown chat is a permanent error",
            exc.code in _PERMANENT and not exc.retryable,
            f"code={exc.code} retryable={exc.retryable}",
        )
    else:
        report.check("unknown chat is a permanent error", False, "Telegram accepted the message")


async def run(chat_id: int, token: str, *, config: DeliveryConfig, limiter: SendLimiter) -> int:
    from polytranslate.delivery.aiogram_bot import AiogramBot  # noqa: PLC0415

    report = Report()
    inner = AiogramBot(token)
    replies = ReplyRecorder()
    inner.client.session.middleware(replies)
    bot = CountingBot(inner, replies)
    store = MemoryStore(chat_id)
    worker = DeliveryWorker(store, bot, limiter, config=config)
    try:
        await _steps(report, store, bot, worker, token)
    except DeliveryError as exc:  # message text never reaches the output
        report.check("no unexpected Bot API error", False, f"code={exc.code}")
    finally:
        await bot.aclose()
    passed = sum(report.results)
    print(f"\n{passed}/{len(report.results)} checks passed", flush=True)
    return 0 if report.ok else 1


async def list_chats(token: str) -> int:
    """Groups the bot saw in the last 24 hours (Telegram keeps updates that long)."""
    from aiogram import Bot  # noqa: PLC0415

    bot = Bot(token)
    try:
        me = await bot.get_me()
        updates = await bot.get_updates(timeout=0, allowed_updates=["message", "my_chat_member"])
    finally:
        await bot.session.close()
    chats: dict[int, str] = {}
    for update in updates:
        chat = (
            update.message.chat
            if update.message
            else update.my_chat_member.chat
            if update.my_chat_member
            else None
        )
        if chat is not None and chat.type in {"group", "supergroup"}:
            chats[chat.id] = f"{chat.type:<10} forum={bool(chat.is_forum)!s:<5} {chat.title}"
    print(f"bot: @{me.username}")
    if not chats:
        print("No groups seen. Add the bot to a group or send a message there, then retry.")
        return 1
    for chat_id, line in sorted(chats.items()):
        print(f"{chat_id:>16}  {line}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="delivery_smoke", description="Live delivery smoke test against the Bot API."
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--chat", type=int, help="id of a test group the bot is a member of")
    target.add_argument("--list-chats", action="store_true", help="show groups the bot saw")
    args = parser.parse_args(argv)
    settings = get_settings()
    if settings.bot_token is None:
        print("BOT_TOKEN is not set.", file=sys.stderr)
        return 2
    token = settings.bot_token.get_secret_value()
    if args.list_chats:
        return asyncio.run(list_chats(token))
    from polytranslate.apps.services import delivery_config, send_limiter  # noqa: PLC0415

    return asyncio.run(
        run(args.chat, token, config=delivery_config(settings), limiter=send_limiter(settings))
    )


if __name__ == "__main__":
    sys.exit(main())
