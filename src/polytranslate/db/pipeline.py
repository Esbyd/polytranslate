"""Pipeline persistence for the listener and the outbox relay (Phase 4, ADR-0011).

* :class:`IngestRepository` (tenant scope) stores incoming messages, edits and deletions. Every
  write first checks the caller's listener lease (fencing, ADR-0011), so a process that lost
  its lease cannot write anything for that user any more.
* :class:`LeaseRepository`, :class:`ShardDirectory` and :class:`OutboxRepository` are system
  scope: they work across tenants for trusted background processes only.

Outbox payloads hold row ids only: no message text, no secrets (ADR-0003).
"""

from __future__ import annotations

import enum
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, exists, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from polytranslate.core.errors import PolyTranslateError
from polytranslate.db.engine import SystemScope, Tenant
from polytranslate.db.models import (
    ChatKind,
    ListenerLease,
    Message,
    MessageMedia,
    OutboxJob,
    OutboxStatus,
    SessionStatus,
    SourceChat,
    SourceCursor,
    TelegramSession,
    User,
    UserSource,
    UserStatus,
)
from polytranslate.domain.media import BOT_UPLOAD_MAX_BYTES, decide, initial_status
from polytranslate.domain.messages import FilterReason, filter_reason, text_hash
from polytranslate.jobs import kinds
from polytranslate.listener.events import IncomingMessage, SourceRef


class LeaseLostError(PolyTranslateError):
    """This process no longer owns the user's listener lease; it must stop at once."""


class IngestOutcome(enum.StrEnum):
    STORED = "stored"  # new message or new version, translation job queued
    DUPLICATE = "duplicate"  # already stored (repeat event, backfill overlap)
    FILTERED = "filtered"  # not eligible (see FilterReason)
    UNCHANGED = "unchanged"  # edit event without a text change (DEC-01)
    UNKNOWN = "unknown"  # edit of a message that was never stored
    INACTIVE = "inactive"  # the source is paused or removed


@dataclass(frozen=True, slots=True)
class IngestResult:
    outcome: IngestOutcome
    message_id: int | None = None
    version: int | None = None
    reason: FilterReason | None = None


def _rowcount(result: Any) -> int:
    return int(getattr(result, "rowcount", 0) or 0)


# --------------------------------------------------------------------------- tenant scope
class IngestRepository:
    def __init__(
        self,
        tenant: Tenant,
        *,
        lease_token: int,
        media_max_bytes: int = BOT_UPLOAD_MAX_BYTES,
    ) -> None:
        self._s = tenant.session
        self._uid = tenant.user_id
        self._token = lease_token
        self._media_max_bytes = media_max_bytes

    async def check_lease(self) -> None:
        """Fail unless our lease is still valid; FOR SHARE blocks a takeover until we commit."""
        token = await self._s.scalar(
            select(ListenerLease.token)
            .where(
                ListenerLease.user_id == self._uid,
                ListenerLease.token == self._token,
                ListenerLease.expires_at > func.now(),
            )
            .with_for_update(read=True)
        )
        if token is None:
            raise LeaseLostError("listener lease lost")

    async def active_sources(self) -> list[SourceRef]:
        rows = await self._s.execute(
            select(
                UserSource.id,
                SourceChat.tg_chat_id,
                SourceChat.kind,
                UserSource.access_hash,
                func.coalesce(SourceCursor.last_message_id, 0),
            )
            .join(SourceChat, SourceChat.id == UserSource.source_chat_id)
            .outerjoin(
                SourceCursor,
                and_(
                    SourceCursor.user_id == UserSource.user_id,
                    SourceCursor.user_source_id == UserSource.id,
                ),
            )
            .where(UserSource.user_id == self._uid, UserSource.is_active.is_(True))
            .order_by(UserSource.id)
        )
        return [
            SourceRef(
                user_source_id=row[0],
                tg_chat_id=row[1],
                kind=row[2],
                access_hash=row[3],
                last_message_id=int(row[4]),
            )
            for row in rows
        ]

    async def record_new(self, source_id: int, message: IncomingMessage) -> IngestResult:
        """FR-022..FR-025: store once, queue one translation job, advance the cursor."""
        await self.check_lease()
        settings = await self._active_settings(source_id)
        if settings is None:
            return IngestResult(IngestOutcome.INACTIVE)
        await self._advance_cursor(source_id, message.message_id)
        reason = filter_reason(
            text=message.text,
            has_media=message.has_media,
            is_forward=message.is_forward,
            settings=settings,
        )
        if reason is not None:
            return IngestResult(IngestOutcome.FILTERED, reason=reason)
        row_id = await self._insert_version(source_id, message, version=1)
        if row_id is None:
            return IngestResult(IngestOutcome.DUPLICATE)
        await self._enqueue(kinds.TRANSLATE_MESSAGE, row_id)
        return IngestResult(IngestOutcome.STORED, message_id=row_id, version=1)

    async def record_edit(self, source_id: int, message: IncomingMessage) -> IngestResult:
        """FR-026 / DEC-01: a new version only when the normalised text really changed."""
        await self.check_lease()
        if await self._active_settings(source_id) is None:
            return IngestResult(IngestOutcome.INACTIVE)
        latest = await self._s.scalar(
            select(Message)
            .where(
                Message.user_id == self._uid,
                Message.user_source_id == source_id,
                Message.tg_message_id == message.message_id,
            )
            .order_by(Message.version.desc())
            .limit(1)
            .with_for_update()
        )
        if latest is None:
            return IngestResult(IngestOutcome.UNKNOWN)
        if text_hash(message.text) == latest.text_hash:
            return IngestResult(IngestOutcome.UNCHANGED, message_id=latest.id)
        version = latest.version + 1
        row_id = await self._insert_version(source_id, message, version=version)
        if row_id is None:
            return IngestResult(IngestOutcome.DUPLICATE)
        await self._enqueue(kinds.TRANSLATE_EDIT, row_id)
        return IngestResult(IngestOutcome.STORED, message_id=row_id, version=version)

    async def record_delete(self, source_id: int | None, tg_message_ids: Sequence[int]) -> int:
        """FR-027 / DEC-02: only mark as deleted; nothing is removed in the destination.

        ``source_id`` is None when Telegram does not say which chat it was (basic groups, whose
        message ids are unique per account); then only basic-group sources are matched.
        """
        await self.check_lease()
        if not tg_message_ids:
            return 0
        conditions = [
            Message.user_id == self._uid,
            Message.tg_message_id.in_(list(tg_message_ids)),
            Message.is_deleted.is_(False),
        ]
        if source_id is not None:
            conditions.append(Message.user_source_id == source_id)
        else:
            groups = (
                select(UserSource.id)
                .join(SourceChat, SourceChat.id == UserSource.source_chat_id)
                .where(UserSource.user_id == self._uid, SourceChat.kind == ChatKind.GROUP)
            )
            conditions.append(Message.user_source_id.in_(groups))
        result = await self._s.execute(
            update(Message)
            .where(*conditions)
            .values(is_deleted=True)
            .execution_options(synchronize_session=False)
        )
        return _rowcount(result)

    # ------------------------------------------------------------------ helpers
    async def _active_settings(self, source_id: int) -> dict[str, Any] | None:
        return await self._s.scalar(
            select(UserSource.settings).where(
                UserSource.id == source_id,
                UserSource.user_id == self._uid,
                UserSource.is_active.is_(True),
            )
        )

    async def _advance_cursor(self, source_id: int, tg_message_id: int) -> None:
        stmt = pg_insert(SourceCursor).values(
            user_id=self._uid, user_source_id=source_id, last_message_id=tg_message_id
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[SourceCursor.user_id, SourceCursor.user_source_id],
            set_={
                "last_message_id": func.greatest(
                    SourceCursor.last_message_id, stmt.excluded.last_message_id
                ),
                "updated_at": func.now(),
            },
        )
        await self._s.execute(stmt)

    async def _insert_version(
        self, source_id: int, message: IncomingMessage, *, version: int
    ) -> int | None:
        stmt = (
            pg_insert(Message)
            .values(
                user_id=self._uid,
                user_source_id=source_id,
                tg_message_id=message.message_id,
                version=version,
                grouped_id=message.grouped_id,
                text=message.text,
                text_hash=text_hash(message.text),
                has_media=message.has_media,
                source_date=message.date,
            )
            .on_conflict_do_nothing(index_elements=["user_source_id", "tg_message_id", "version"])
            .returning(Message.id)
        )
        row_id = await self._s.scalar(stmt)
        if row_id is not None and message.media is not None:
            await self._insert_media(source_id, row_id, message)
        return row_id

    async def _insert_media(self, source_id: int, row_id: int, message: IncomingMessage) -> None:
        """FR-036 / P0-08: metadata only; the size and protected rules decide the status."""
        media = message.media
        assert media is not None  # noqa: S101 - checked by the caller
        protected = message.is_protected or bool(
            await self._s.scalar(
                select(SourceChat.is_protected)
                .join(UserSource, UserSource.source_chat_id == SourceChat.id)
                .where(UserSource.id == source_id, UserSource.user_id == self._uid)
            )
        )
        skip = decide(media, is_protected=protected, max_bytes=self._media_max_bytes)
        await self._s.execute(
            pg_insert(MessageMedia)
            .values(
                user_id=self._uid,
                message_id=row_id,
                kind=media.kind.value,
                file_unique_id=media.file_unique_id,
                size_bytes=media.size_bytes,
                mime_type=media.mime_type,
                file_name=media.file_name,
                status=initial_status(skip),
                error_code=None if skip is None else skip.value,
            )
            .on_conflict_do_nothing(index_elements=["message_id"])
        )

    async def _enqueue(self, kind: str, message_row_id: int) -> None:
        await self._s.execute(
            pg_insert(OutboxJob)
            .values(
                user_id=self._uid,
                kind=kind,
                payload={"message_id": message_row_id},
                dedup_key=kinds.dedup_key(kind, message_row_id),
            )
            .on_conflict_do_nothing(index_elements=["dedup_key"])
        )


# --------------------------------------------------------------------------- system scope
class LeaseRepository:
    """Listener leases with fencing tokens. All times come from the database clock."""

    def __init__(self, scope: SystemScope) -> None:
        self._s = scope.session

    async def acquire(self, user_id: int, owner: str, ttl_s: float) -> int | None:
        """Take a free or expired lease; returns the new fencing token, or None if held."""
        values = pg_insert(ListenerLease).values(
            user_id=user_id,
            owner=owner,
            token=1,
            expires_at=func.now() + timedelta(seconds=ttl_s),
        )
        stmt = values.on_conflict_do_update(
            index_elements=[ListenerLease.user_id],
            set_={
                "owner": values.excluded.owner,
                "token": ListenerLease.token + 1,
                "expires_at": values.excluded.expires_at,
                "acquired_at": func.now(),
            },
            where=ListenerLease.expires_at <= func.now(),
        ).returning(ListenerLease.token)
        return await self._s.scalar(stmt)

    async def renew(self, user_id: int, owner: str, token: int, ttl_s: float) -> bool:
        result = await self._s.execute(
            update(ListenerLease)
            .where(
                ListenerLease.user_id == user_id,
                ListenerLease.owner == owner,
                ListenerLease.token == token,
                ListenerLease.expires_at > func.now(),
            )
            .values(expires_at=func.now() + timedelta(seconds=ttl_s))
            .execution_options(synchronize_session=False)
        )
        return _rowcount(result) == 1

    async def release(self, user_id: int, owner: str, token: int) -> bool:
        """Expire the lease instead of deleting it: the row keeps the token, so the next
        owner gets ``token + 1`` and a stale process can never be handed its old token again.
        """
        result = await self._s.execute(
            update(ListenerLease)
            .where(
                ListenerLease.user_id == user_id,
                ListenerLease.owner == owner,
                ListenerLease.token == token,
                ListenerLease.expires_at > func.now(),
            )
            .values(expires_at=func.now())
            .execution_options(synchronize_session=False)
        )
        return _rowcount(result) == 1


class ShardDirectory:
    """Which users a listener shard should serve: active user, active session, active source."""

    def __init__(self, scope: SystemScope) -> None:
        self._s = scope.session

    async def candidates(self, shard_index: int, shard_count: int) -> list[int]:
        if not 0 <= shard_index < shard_count:
            raise ValueError("need 0 <= shard_index < shard_count")
        rows = await self._s.scalars(
            select(User.id)
            .where(
                User.status == UserStatus.ACTIVE,
                (User.id % shard_count) == shard_index,
                exists().where(
                    TelegramSession.user_id == User.id,
                    TelegramSession.status == SessionStatus.ACTIVE,
                ),
                exists().where(UserSource.user_id == User.id, UserSource.is_active.is_(True)),
            )
            .order_by(User.id)
        )
        return list(rows)


class OutboxRepository:
    """Durable job rows (ADR-0003). Claimed with SKIP LOCKED so relays never block each other."""

    def __init__(self, scope: SystemScope) -> None:
        self._s = scope.session

    async def claim(self, batch: int) -> Sequence[OutboxJob]:
        return (
            await self._s.scalars(
                select(OutboxJob)
                .where(
                    OutboxJob.status == OutboxStatus.PENDING,
                    OutboxJob.available_at <= func.now(),
                )
                .order_by(OutboxJob.available_at, OutboxJob.id)
                .limit(batch)
                .with_for_update(skip_locked=True)
            )
        ).all()

    def mark_dispatched(self, job: OutboxJob) -> None:
        job.status = OutboxStatus.DISPATCHED
        job.dispatched_at = func.now()
        job.attempts = job.attempts + 1
        job.last_error_code = None

    def postpone(self, job: OutboxJob, *, delay_s: float, error_code: str) -> None:
        """Publishing failed (broker trouble): retry later; this is not a job attempt."""
        job.available_at = func.now() + timedelta(seconds=delay_s)
        job.last_error_code = error_code[:64]

    async def requeue_stale(self, *, ack_timeout_s: float, max_attempts: int) -> tuple[int, int]:
        """Dispatched but never acknowledged (lost by Redis or a crashed worker).

        Returns ``(requeued, failed)``; a job dispatched ``max_attempts`` times is dead-lettered.
        """
        stale = and_(
            OutboxJob.status == OutboxStatus.DISPATCHED,
            OutboxJob.dispatched_at < func.now() - timedelta(seconds=ack_timeout_s),
        )
        failed = await self._s.execute(
            update(OutboxJob)
            .where(stale, OutboxJob.attempts >= max_attempts)
            .values(status=OutboxStatus.FAILED, last_error_code="ack_timeout")
            .execution_options(synchronize_session=False)
        )
        requeued = await self._s.execute(
            update(OutboxJob)
            .where(stale, OutboxJob.attempts < max_attempts)
            .values(status=OutboxStatus.PENDING, available_at=func.now())
            .execution_options(synchronize_session=False)
        )
        return _rowcount(requeued), _rowcount(failed)

    async def complete(self, job_id: int) -> bool:
        """Called by the worker that finished the job (Phase 5+)."""
        result = await self._s.execute(
            update(OutboxJob)
            .where(OutboxJob.id == job_id, OutboxJob.status == OutboxStatus.DISPATCHED)
            .values(status=OutboxStatus.DONE)
            .execution_options(synchronize_session=False)
        )
        return _rowcount(result) == 1

    async def get(self, job_id: int) -> OutboxJob | None:
        return await self._s.get(OutboxJob, job_id)

    async def retry_later(self, job_id: int, *, delay_s: float, error_code: str) -> bool:
        """The worker hit a temporary error: back to ``pending``, published again after the delay.

        ``attempts`` already grew when the row was dispatched, so it counts worker attempts too.
        """
        result = await self._s.execute(
            update(OutboxJob)
            .where(OutboxJob.id == job_id, OutboxJob.status == OutboxStatus.DISPATCHED)
            .values(
                status=OutboxStatus.PENDING,
                available_at=func.now() + timedelta(seconds=delay_s),
                last_error_code=error_code[:64],
            )
            .execution_options(synchronize_session=False)
        )
        return _rowcount(result) == 1

    async def fail(self, job_id: int, *, error_code: str) -> bool:
        """Dead-letter: the job will not be tried again."""
        result = await self._s.execute(
            update(OutboxJob)
            .where(
                OutboxJob.id == job_id,
                OutboxJob.status.in_((OutboxStatus.PENDING, OutboxStatus.DISPATCHED)),
            )
            .values(status=OutboxStatus.FAILED, last_error_code=error_code[:64])
            .execution_options(synchronize_session=False)
        )
        return _rowcount(result) == 1
