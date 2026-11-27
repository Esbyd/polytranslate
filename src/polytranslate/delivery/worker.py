"""Delivery job handling (FR-016..FR-021, FR-037, FR-039, FR-040, DEC-01, DEC-06, NFR-009).

One outbox job delivers one finished translation to every destination group of its owner. Each
destination is independent: a group without rights never holds up another group.

* A ``pending`` destination is checked first (membership, send rights, forum, topic rights);
  destinations that are not ``ok`` get ``skipped/destination_<status>`` parts.
* Forum with topic rights -> one topic per source (P0-02), created once and reused (FR-019,
  FR-020); a renamed source renames its topic, and a failed rename never stops delivery
  (FR-021). A deleted topic is recreated once; a closed topic, a group that turned topics off,
  or missing topic rights fall back to plain sends into the General topic (DEC-06).
* Every part is recorded in ``deliveries``: ``sent``, ``retrying``, ``failed`` or ``skipped``
  (FR-039). Parts already finished are never sent again (NFR-009); a crash between the send
  and the database write can still repeat one part - exactly-once is not claimed at the
  Telegram boundary.
* Temporary errors (network, server, flood control) retry the job with backoff and never wait
  less than Telegram's ``retry_after``; permanent errors are never retried (FR-040, NFR-010).
* A correction for an edited source message is marked as such and replies to the delivered
  original when there is one (DEC-01).

Message text never appears in logs or errors.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Final, Protocol

from polytranslate.core.logging import get_logger
from polytranslate.db.models import BotStatus, DeliveryStatus, MediaStatus, OutboxStatus
from polytranslate.delivery import bot as api
from polytranslate.delivery.bot import BotApi, DeliveryError, MediaUpload
from polytranslate.delivery.destinations import CheckResult, check_destination
from polytranslate.delivery.ratelimit import SendLimiter
from polytranslate.delivery.render import (
    CAPTION_LIMIT,
    PROTECTED_NOTE,
    TOO_LARGE_NOTE,
    UNAVAILABLE_NOTE,
    SourceInfo,
    caption_label,
    render_parts,
    source_footer,
    topic_name,
    utf16_len,
    validate_topic_template,
)
from polytranslate.domain.media import ALBUM_MAX_ITEMS, MediaKind, MediaSkip, upload_kind
from polytranslate.domain.messages import normalize_text
from polytranslate.jobs import kinds
from polytranslate.jobs.outcome import JobOutcome
from polytranslate.jobs.retry import RetryPolicy

if TYPE_CHECKING:
    from pathlib import Path

    from polytranslate.media.storage import MediaStorage

log = get_logger("polytranslate.delivery.worker")

_JOB_RETRY: Final = RetryPolicy(base_s=5.0, max_s=1800.0)
_GONE_CODES: Final = frozenset({api.BOT_REMOVED, api.CHAT_NOT_FOUND})
# Phase 8: a media send that fails for one of these reasons goes out as text instead.
_MEDIA_FALLBACK_CODES: Final = frozenset(
    {api.MEDIA_FORBIDDEN, api.MEDIA_REJECTED, api.MEDIA_MISSING, api.TOO_LARGE, api.BAD_REQUEST}
)
MEDIA_PENDING: Final = "media_pending"  # the listener has not downloaded the media yet


@dataclass(frozen=True, slots=True)
class DeliveryJobRef:
    job_id: int
    kind: str
    status: OutboxStatus
    attempts: int
    user_id: int | None
    translation_id: int | None


@dataclass(frozen=True, slots=True)
class TopicRef:
    tg_topic_id: int
    name: str | None


@dataclass(frozen=True, slots=True)
class DestinationRef:
    destination_id: int
    tg_chat_id: int
    bot_status: BotStatus
    is_forum: bool = False
    can_manage_topics: bool = False
    topic: TopicRef | None = None  # this source's topic in this group, if one exists
    finished_parts: frozenset[int] = frozenset()  # sent, failed or skipped earlier
    reply_to: int | None = None  # DEC-01: first part delivered for the previous version

    @property
    def uses_topics(self) -> bool:
        return self.bot_status is BotStatus.OK and self.is_forum and self.can_manage_topics


@dataclass(frozen=True, slots=True)
class MediaRef:
    """One media item this delivery carries (Phase 8). The file name is never logged."""

    media_id: int
    tg_message_id: int
    kind: MediaKind
    status: MediaStatus
    storage_path: str | None = None
    size_bytes: int | None = None
    file_name: str | None = None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class DeliveryContext:
    """Everything one job needs, read in a single tenant transaction."""

    user_id: int
    translation_id: int
    user_source_id: int
    lang: str
    text: str | None
    is_deleted: bool
    is_correction: bool  # the message version is an edit (DEC-01)
    has_media: bool
    tg_message_id: int
    source: SourceInfo
    destinations: tuple[DestinationRef, ...]
    # Phase 8: the media this delivery reposts - this message's item, or every item of its
    # album. Empty when another language or another album message carries the media.
    media: tuple[MediaRef, ...] = ()
    album_member: bool = False  # an album message whose media the first album message carries
    media_wait_s: float = 0.0  # > 0: the album may still be arriving, wait this long first


@dataclass(frozen=True, slots=True)
class _Piece:
    """One delivered part: a text message, or uploads with ``text`` as their caption."""

    text: str
    uploads: tuple[MediaUpload, ...] = ()
    unavailable: str = ""  # sent instead when Telegram refuses the uploads
    too_large: str = ""  # sent instead when Telegram says the uploads are too large


class DeliveryStore(Protocol):
    async def load_job(self, job_id: int) -> DeliveryJobRef | None: ...

    async def load_context(self, user_id: int, translation_id: int) -> DeliveryContext | None: ...

    async def save_check(self, user_id: int, destination_id: int, result: CheckResult) -> None: ...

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
        """False when the change is impossible (the new chat id is already another group)."""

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
        """Store a new topic; returns the topic id in effect (another worker may have won)."""

    async def save_topic_name(
        self, user_id: int, destination_id: int, user_source_id: int, name: str
    ) -> None: ...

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
    ) -> None: ...

    async def complete_job(self, job_id: int) -> bool: ...

    async def retry_job(self, job_id: int, *, delay_s: float, error_code: str) -> bool: ...

    async def fail_job(self, job_id: int, *, error_code: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class DeliveryConfig:
    topic_template: str = "{title}"
    max_attempts: int = 8
    retry: RetryPolicy = _JOB_RETRY

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        validate_topic_template(self.topic_template)


@dataclass(slots=True)
class _Route:
    chat_id: int
    topic_id: int | None = None


@dataclass(slots=True)
class _Unsent:
    """Parts of one destination that must wait for the next attempt."""

    destination_id: int
    parts: list[int] = field(default_factory=list)


class DeliveryWorker:
    def __init__(
        self,
        store: DeliveryStore,
        bot: BotApi,
        limiter: SendLimiter,
        *,
        config: DeliveryConfig | None = None,
        storage: MediaStorage | None = None,
    ) -> None:
        self._store = store
        self._bot = bot
        self._limiter = limiter
        self._config = config or DeliveryConfig()
        self._storage = storage  # None: media is never reposted, only noted

    async def handle(self, job_id: int) -> JobOutcome:  # noqa: PLR0911 - one exit per case
        job = await self._store.load_job(job_id)
        if job is None:
            log.warning("job_missing", job_id=job_id)
            return JobOutcome.MISSING
        if job.status in {OutboxStatus.DONE, OutboxStatus.FAILED}:
            return JobOutcome.ALREADY_FINISHED
        if job.kind not in kinds.DELIVERY or job.user_id is None or job.translation_id is None:
            await self._store.fail_job(job_id, error_code="bad_job")
            log.error("job_invalid", job_id=job_id, kind=job.kind)
            return JobOutcome.FAILED

        ctx = await self._store.load_context(job.user_id, job.translation_id)
        if ctx is None:  # translation, message or user gone: nothing left to deliver
            await self._store.complete_job(job_id)
            return JobOutcome.DONE
        if not ctx.destinations:
            log.info("no_destination", job_id=job_id, user_id=ctx.user_id)
            await self._store.complete_job(job_id)
            return JobOutcome.DONE

        skip_code = _skip_code(ctx)
        if skip_code is not None:
            for dest in ctx.destinations:
                if 1 not in dest.finished_parts:
                    await self._save(ctx, dest, 1, DeliveryStatus.SKIPPED, error_code=skip_code)
            await self._store.complete_job(job_id)
            return JobOutcome.DONE

        last_attempt = job.attempts >= self._config.max_attempts
        if ctx.media_wait_s > 0 and not last_attempt:
            # The album is still arriving or the listener has not stored the files yet; on the
            # last attempt whatever is there goes out and the rest is noted as unavailable.
            delay = max(ctx.media_wait_s, self._config.retry.delay(max(1, job.attempts)))
            await self._store.retry_job(job_id, delay_s=delay, error_code=MEDIA_PENDING)
            log.info("media_wait", job_id=job_id, delay_s=round(delay, 1))
            return JobOutcome.RETRY
        parts = await self._pieces(ctx)
        unsent: list[_Unsent] = []
        last_error: DeliveryError | None = None
        for dest in ctx.destinations:
            waiting, error = await self._deliver_to(ctx, dest, parts, last_attempt=last_attempt)
            if waiting.parts and error is not None:
                unsent.append(waiting)
                last_error = _longer_wait(last_error, error)
        return await self._conclude(job, ctx, unsent, last_error)

    # ------------------------------------------------------------------ one destination
    async def _deliver_to(
        self,
        ctx: DeliveryContext,
        dest: DestinationRef,
        parts: Sequence[_Piece],
        *,
        last_attempt: bool,
    ) -> tuple[_Unsent, DeliveryError | None]:
        """Sends the parts in order. Returns the parts a temporary error stopped and that
        error; on the last attempt those parts are recorded as ``failed`` instead."""
        todo = [n for n in range(1, len(parts) + 1) if n not in dest.finished_parts]
        waiting = _Unsent(dest.destination_id)
        if not todo:
            return waiting, None
        number = todo[0]
        try:
            dest = await self._ready(ctx, dest)
            if dest.bot_status is not BotStatus.OK:
                code = f"destination_{dest.bot_status.value}"
                for n in todo:
                    await self._save(ctx, dest, n, DeliveryStatus.SKIPPED, error_code=code)
                return waiting, None
            route = _Route(dest.tg_chat_id)
            if dest.uses_topics:
                route.topic_id = await self._topic(ctx, dest)
            for number in todo:
                reply_to = dest.reply_to if number == 1 else None
                message_id = await self._send(ctx, dest, route, parts[number - 1], reply_to)
                await self._save(
                    ctx, dest, number, DeliveryStatus.SENT,
                    tg_message_id=message_id, tg_topic_id=route.topic_id,
                )  # fmt: skip
        except DeliveryError as exc:
            rest = todo[todo.index(number) :]
            if exc.retryable:
                status = DeliveryStatus.FAILED if last_attempt else DeliveryStatus.RETRYING
                for n in rest:
                    await self._save(ctx, dest, n, status, error_code=exc.code)
                waiting.parts = rest
                log.warning("delivery_retry", user_id=ctx.user_id,
                            destination_id=dest.destination_id, code=exc.code)  # fmt: skip
                return waiting, exc
            await self._note_permanent(ctx, dest, exc)
            for n in rest:
                await self._save(ctx, dest, n, DeliveryStatus.FAILED, error_code=exc.code)
            log.warning("delivery_failed", user_id=ctx.user_id,
                        destination_id=dest.destination_id, code=exc.code)  # fmt: skip
            return waiting, None
        log.info("delivery_done", user_id=ctx.user_id, destination_id=dest.destination_id,
                 parts=len(todo), topic=route.topic_id is not None)  # fmt: skip
        return waiting, None

    # ------------------------------------------------------------------ media (Phase 8)
    async def _pieces(self, ctx: DeliveryContext) -> list[_Piece]:
        """The parts to send, in order.

        * No media to repost: the translated text, split as before.
        * Media and a translation that fits a caption: the files with the text as caption.
        * A longer translation: the files labelled with the language, then the text parts.
        * Files that are protected, too large or gone: the text says why (never silently).
        """
        text = ctx.text or ""

        def render(note: str | None, *, has_media: bool) -> list[str]:
            return render_parts(
                text, lang=ctx.lang, source=ctx.source, tg_message_id=ctx.tg_message_id,
                is_correction=ctx.is_correction, has_media=has_media, media_note=note,
            )  # fmt: skip

        def footer(note: str | None) -> str:
            return source_footer(ctx.source, ctx.tg_message_id, media_note=note)

        if not ctx.media or ctx.is_correction:
            return [_Piece(part) for part in render(None, has_media=ctx.has_media)]
        uploads, missing = await self._uploads(ctx.media)
        note = _media_note(ctx, missing) if missing else None
        if not uploads:
            parts = render(note, has_media=True)
            return [_Piece(part) for part in parts] or [_Piece(footer(note or UNAVAILABLE_NOTE))]

        captions = render(note, has_media=False)
        fits = len(captions) <= 1 and all(utf16_len(c) <= CAPTION_LIMIT for c in captions)
        label = caption_label(ctx.lang)

        def instead(fallback_note: str, *, first: bool) -> str:
            if first and fits:
                return (render(fallback_note, has_media=True) or [footer(fallback_note)])[0]
            return f"{label}\n{footer(fallback_note)}"

        pieces: list[_Piece] = []
        for number, group in enumerate(_album_groups(uploads)):
            first = number == 0
            if first:
                caption = (captions[0] if captions else footer(note)) if fits else label
            else:
                caption = ""
            pieces.append(
                _Piece(
                    caption,
                    uploads=group,
                    unavailable=instead(UNAVAILABLE_NOTE, first=first),
                    too_large=instead(TOO_LARGE_NOTE, first=first),
                )
            )
        if not fits:
            pieces.extend(_Piece(part) for part in captions)
        return pieces

    async def _uploads(self, media: Sequence[MediaRef]) -> tuple[list[MediaUpload], list[MediaRef]]:
        """Files ready to upload, in album order, and the items that have no file."""
        uploads: list[MediaUpload] = []
        missing: list[MediaRef] = []
        for item in sorted(media, key=lambda m: (m.tg_message_id, m.media_id)):
            path = await self._stored_file(item)
            if path is None:
                missing.append(item)
            else:
                kind = upload_kind(item.kind, item.size_bytes)
                uploads.append(MediaUpload(path, kind, item.file_name))
        return uploads, missing

    async def _stored_file(self, item: MediaRef) -> Path | None:
        if self._storage is None or item.status is not MediaStatus.STORED:
            return None
        if not item.storage_path:
            return None
        try:
            path = self._storage.resolve(item.storage_path)
        except ValueError:
            log.warning("media_path_invalid", media_id=item.media_id)
            return None
        return path if await asyncio.to_thread(path.is_file) else None

    async def _ready(self, ctx: DeliveryContext, dest: DestinationRef) -> DestinationRef:
        """FR-016..FR-018: a destination nobody checked yet is checked before its first use."""
        if dest.bot_status is not BotStatus.PENDING:
            return dest
        result = await check_destination(self._bot, dest.tg_chat_id)
        await self._store.save_check(ctx.user_id, dest.destination_id, result)
        log.info("destination_checked", user_id=ctx.user_id,
                 destination_id=dest.destination_id, reason=result.reason.value)  # fmt: skip
        return replace(
            dest,
            bot_status=result.bot_status,
            is_forum=result.is_forum,
            can_manage_topics=result.can_manage_topics,
        )

    async def _send(
        self,
        ctx: DeliveryContext,
        dest: DestinationRef,
        route: _Route,
        piece: _Piece,
        reply_to: int | None,
    ) -> int:
        """One send; a recoverable error (topic gone, chat migrated, ...) gets one more try.

        Media that Telegram refuses (no media rights, a file it cannot take, too large) goes
        out as text with a note instead; the group still gets the translation (Phase 8).
        """
        try:
            return await self._send_once(route, piece, reply_to)
        except DeliveryError as exc:
            if piece.uploads and exc.code in _MEDIA_FALLBACK_CODES:
                log.warning("media_fallback", user_id=ctx.user_id,
                            destination_id=dest.destination_id, code=exc.code)  # fmt: skip
                text = piece.too_large if exc.code == api.TOO_LARGE else piece.unavailable
                return await self._send(ctx, dest, route, _Piece(text), reply_to)
            if not await self._recover(ctx, dest, route, exc):
                raise
        return await self._send_once(route, piece, reply_to)

    async def _send_once(self, route: _Route, piece: _Piece, reply_to: int | None) -> int:
        # An album counts as one message per item towards Telegram's limits.
        for _ in range(max(1, len(piece.uploads))):
            await self._limiter.acquire(route.chat_id)
        try:
            if piece.uploads:
                return await self._bot.send_media(
                    route.chat_id, piece.uploads, caption=piece.text or None,
                    topic_id=route.topic_id, reply_to=reply_to,
                )  # fmt: skip
            return await self._bot.send_text(
                route.chat_id, piece.text, topic_id=route.topic_id, reply_to=reply_to
            )
        except DeliveryError as exc:
            if exc.code == api.FLOOD:
                self._limiter.penalize(route.chat_id, exc.retry_after_s)
            raise

    async def _recover(
        self, ctx: DeliveryContext, dest: DestinationRef, route: _Route, exc: DeliveryError
    ) -> bool:
        """Adjusts ``route`` after an error that another send can get past."""
        uid, did = ctx.user_id, dest.destination_id
        if exc.code == api.CHAT_MIGRATED and exc.migrate_to_chat_id is not None:
            # A basic group became a supergroup: same group, new id.
            if not await self._store.update_destination(
                uid, did, tg_chat_id=exc.migrate_to_chat_id
            ):
                return False
            route.chat_id, route.topic_id = exc.migrate_to_chat_id, None
            log.info("destination_migrated", user_id=uid, destination_id=did)
            return True
        if exc.code == api.TOPIC_MISSING and route.topic_id is not None:
            route.topic_id = await self._create_topic(ctx, dest, replaces=route.topic_id)
            return True
        if exc.code == api.TOPIC_CLOSED and route.topic_id is not None:
            route.topic_id = None  # an admin closed it: General topic for now (DEC-06)
            log.info("topic_closed", user_id=uid, destination_id=did)
            return True
        if exc.code == api.NOT_FORUM and route.topic_id is not None:
            await self._store.update_destination(uid, did, is_forum=False)
            route.topic_id = None
            return True
        return False

    async def _note_permanent(
        self, ctx: DeliveryContext, dest: DestinationRef, exc: DeliveryError
    ) -> None:
        """Remember what a permanent error says about the group, so later jobs skip it."""
        if exc.code == api.MISSING_RIGHTS:
            status = BotStatus.MISSING_RIGHTS
        elif exc.code in _GONE_CODES:
            status = BotStatus.REMOVED
        else:
            return
        await self._store.update_destination(ctx.user_id, dest.destination_id, bot_status=status)

    # ------------------------------------------------------------------ topics
    async def _topic(self, ctx: DeliveryContext, dest: DestinationRef) -> int | None:
        name = topic_name(ctx.source, self._config.topic_template)
        if dest.topic is None:
            return await self._create_topic(ctx, dest, replaces=None, name=name)
        if dest.topic.name != name:
            await self._rename_topic(ctx, dest, dest.topic.tg_topic_id, name)
        return dest.topic.tg_topic_id

    async def _rename_topic(
        self, ctx: DeliveryContext, dest: DestinationRef, topic_id: int, name: str
    ) -> None:
        """FR-021: a failed rename is logged and never stops the delivery."""
        try:
            await self._limiter.acquire(dest.tg_chat_id)
            await self._bot.rename_topic(dest.tg_chat_id, topic_id, name)
        except DeliveryError as exc:
            log.warning("topic_rename_failed", user_id=ctx.user_id,
                        destination_id=dest.destination_id, code=exc.code)  # fmt: skip
            return
        await self._store.save_topic_name(
            ctx.user_id, dest.destination_id, ctx.user_source_id, name
        )

    async def _create_topic(
        self,
        ctx: DeliveryContext,
        dest: DestinationRef,
        *,
        replaces: int | None,
        name: str | None = None,
    ) -> int | None:
        """Returns the topic to send to, or None for a plain send into General (DEC-06).

        Retryable errors propagate: the whole destination is retried later.
        """
        name = name or topic_name(ctx.source, self._config.topic_template)
        uid, did = ctx.user_id, dest.destination_id
        try:
            await self._limiter.acquire(dest.tg_chat_id)
            created = await self._bot.create_topic(dest.tg_chat_id, name)
        except DeliveryError as exc:
            if exc.retryable:
                raise
            if exc.code == api.MISSING_RIGHTS:
                await self._store.update_destination(uid, did, can_manage_topics=False)
            elif exc.code == api.NOT_FORUM:
                await self._store.update_destination(uid, did, is_forum=False)
            elif exc.code in _GONE_CODES:
                raise  # nothing can be sent there at all
            log.warning("topic_create_failed", user_id=uid, destination_id=did, code=exc.code)
            return None
        topic_id = await self._store.save_topic(
            uid, did, ctx.user_source_id, tg_topic_id=created, name=name, replaces=replaces
        )
        if topic_id != created:  # another worker created one at the same time: use theirs
            log.warning("topic_race", user_id=uid, destination_id=did)
        else:
            log.info(
                "topic_created", user_id=uid, destination_id=did, recreated=replaces is not None
            )
        return topic_id

    # ------------------------------------------------------------------ job end
    async def _save(
        self,
        ctx: DeliveryContext,
        dest: DestinationRef,
        part_no: int,
        status: DeliveryStatus,
        *,
        tg_message_id: int | None = None,
        tg_topic_id: int | None = None,
        error_code: str | None = None,
    ) -> None:
        await self._store.save_part(
            ctx.user_id, ctx.translation_id, dest.destination_id, part_no,
            status=status, tg_message_id=tg_message_id, tg_topic_id=tg_topic_id,
            error_code=error_code[:64] if error_code else None,
        )  # fmt: skip

    async def _conclude(
        self,
        job: DeliveryJobRef,
        ctx: DeliveryContext,
        unsent: list[_Unsent],
        error: DeliveryError | None,
    ) -> JobOutcome:
        job_id = job.job_id
        if not unsent or error is None:
            await self._store.complete_job(job_id)
            log.info("job_done", job_id=job_id, destinations=len(ctx.destinations))
            return JobOutcome.DONE
        if job.attempts >= self._config.max_attempts:  # the parts were already marked failed
            await self._store.fail_job(job_id, error_code=error.code)
            log.error("job_failed", job_id=job_id, code=error.code, attempts=job.attempts)
            return JobOutcome.FAILED
        # NFR-010: backoff with jitter, and never earlier than Telegram asked for.
        delay = max(self._config.retry.delay(max(1, job.attempts)), error.retry_after_s)
        await self._store.retry_job(job_id, delay_s=delay, error_code=error.code)
        log.warning("job_retry", job_id=job_id, code=error.code, delay_s=round(delay, 1))
        return JobOutcome.RETRY


def _skip_code(ctx: DeliveryContext) -> str | None:
    if ctx.is_deleted:
        return "source_deleted"
    carries_media = bool(ctx.media) and not ctx.is_correction
    if not normalize_text(ctx.text) and not carries_media:
        return "no_text"
    return None


def _media_note(ctx: DeliveryContext, missing: Sequence[MediaRef]) -> str:
    """Why some or all of the media is not reposted."""
    codes = {item.error_code for item in missing}
    if ctx.source.is_protected or MediaSkip.PROTECTED.value in codes:
        return PROTECTED_NOTE
    if MediaSkip.TOO_LARGE.value in codes:
        return TOO_LARGE_NOTE
    return UNAVAILABLE_NOTE


def _album_groups(uploads: Sequence[MediaUpload]) -> list[tuple[MediaUpload, ...]]:
    """Bot API media groups: photos and videos may mix, documents only go with documents."""
    visual = [item for item in uploads if item.kind is not MediaKind.DOCUMENT]
    documents = [item for item in uploads if item.kind is MediaKind.DOCUMENT]
    return [
        tuple(items[start : start + ALBUM_MAX_ITEMS])
        for items in (visual, documents)
        for start in range(0, len(items), ALBUM_MAX_ITEMS)
    ]


def _longer_wait(current: DeliveryError | None, new: DeliveryError) -> DeliveryError:
    if current is None or new.retry_after_s > current.retry_after_s:
        return new
    return current
