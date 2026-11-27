"""Media persistence (Phase 8, FR-036, FR-038, DEC-04, NFR-015).

* :class:`MediaRepository` (tenant scope) is used by the user's listener: it lists the media
  items still to download and records the outcome. Every write checks the listener lease first
  (fencing, ADR-0011), exactly like ingestion.
* :class:`JanitorRepository` (system scope) expires temporary files, gives up on media that was
  never fetched within the TTL and deletes messages and dispatched jobs past the retention.

All times come from the database clock. No file name, caption or message text is ever logged
or returned in errors.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import and_, case, delete, func, select, update

from polytranslate.db.engine import SystemScope, Tenant
from polytranslate.db.models import MediaStatus, Message, MessageMedia, OutboxJob, OutboxStatus
from polytranslate.db.pipeline import IngestRepository
from polytranslate.domain.media import MediaFailure, MediaJob

_ENDS: frozenset[MediaStatus | None] = frozenset({None, MediaStatus.SKIPPED, MediaStatus.FAILED})


def _rowcount(result: Any) -> int:
    return int(getattr(result, "rowcount", 0) or 0)


# --------------------------------------------------------------------------- tenant scope
class MediaRepository:
    def __init__(self, tenant: Tenant, *, lease_token: int) -> None:
        self._s = tenant.session
        self._uid = tenant.user_id
        self._lease = IngestRepository(tenant, lease_token=lease_token)

    async def pending(self, limit: int) -> list[MediaJob]:
        """Allowed media of live messages that has not been downloaded yet, oldest first."""
        rows = await self._s.execute(
            select(
                MessageMedia.id, Message.user_source_id, Message.tg_message_id,
                MessageMedia.attempts,
            )
            .join(
                Message,
                and_(
                    Message.user_id == MessageMedia.user_id,
                    Message.id == MessageMedia.message_id,
                ),
            )
            .where(
                MessageMedia.user_id == self._uid,
                MessageMedia.status == MediaStatus.PENDING,
                Message.is_deleted.is_(False),
            )
            .order_by(MessageMedia.id)
            .limit(limit)
        )  # fmt: skip
        return [
            MediaJob(
                media_id=int(row[0]),
                user_source_id=int(row[1]),
                tg_message_id=int(row[2]),
                attempts=int(row[3]),
            )
            for row in rows
        ]

    async def stored(self, media_id: int, *, path: str, size_bytes: int, ttl_s: int) -> bool:
        """The file is on the volume and expires ``ttl_s`` seconds from now.

        False when the row is no longer pending (expired by the janitor meanwhile); the caller
        then removes the file it just wrote.
        """
        await self._lease.check_lease()
        result = await self._s.execute(
            update(MessageMedia)
            .where(
                MessageMedia.id == media_id,
                MessageMedia.user_id == self._uid,
                MessageMedia.status == MediaStatus.PENDING,
            )
            .values(
                status=MediaStatus.STORED,
                storage_path=path,
                size_bytes=size_bytes,
                expires_at=func.now() + timedelta(seconds=ttl_s),
                error_code=None,
                attempts=MessageMedia.attempts + 1,
            )
            .execution_options(synchronize_session=False)
        )
        return _rowcount(result) == 1

    async def failed(self, media_id: int, code: str, *, status: MediaStatus | None) -> None:
        """Count one failed attempt. ``status`` ends the item (SKIPPED or FAILED); None retries."""
        if status not in _ENDS:
            raise ValueError("a failure ends as skipped or failed, or stays pending")
        await self._lease.check_lease()
        values: dict[str, Any] = {"error_code": code, "attempts": MessageMedia.attempts + 1}
        if status is not None:
            values["status"] = status
        await self._s.execute(
            update(MessageMedia)
            .where(
                MessageMedia.id == media_id,
                MessageMedia.user_id == self._uid,
                MessageMedia.status == MediaStatus.PENDING,
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )


# --------------------------------------------------------------------------- system scope
class JanitorRepository:
    """Cross-tenant cleanup for the janitor service only."""

    def __init__(self, scope: SystemScope) -> None:
        self._s = scope.session

    async def expired_files(self, limit: int) -> list[tuple[int, str]]:
        """``(media_id, storage_path)`` of files whose TTL has passed, oldest first."""
        rows = await self._s.execute(
            select(MessageMedia.id, MessageMedia.storage_path)
            .where(MessageMedia.storage_path.is_not(None), MessageMedia.expires_at <= func.now())
            .order_by(MessageMedia.expires_at)
            .limit(limit)
        )
        return [(int(row[0]), str(row[1])) for row in rows]

    async def forget_file(self, media_id: int) -> None:
        """The file is gone: clear the path; a stored item becomes deleted."""
        await self._s.execute(
            update(MessageMedia)
            .where(MessageMedia.id == media_id)
            .values(
                storage_path=None,
                status=case(
                    (MessageMedia.status == MediaStatus.STORED, MediaStatus.DELETED.value),
                    else_=MessageMedia.status,
                ),
            )
            .execution_options(synchronize_session=False)
        )

    async def expire_pending(self, ttl_s: int) -> int:
        """Media still not fetched after the TTL is given up (the listener was away too long)."""
        result = await self._s.execute(
            update(MessageMedia)
            .where(
                MessageMedia.status == MediaStatus.PENDING,
                MessageMedia.created_at < func.now() - timedelta(seconds=ttl_s),
            )
            .values(status=MediaStatus.FAILED, error_code=MediaFailure.EXPIRED.value)
            .execution_options(synchronize_session=False)
        )
        return _rowcount(result)

    async def delete_old_messages(self, retention_days: int, limit: int) -> int:
        """Messages past the retention, with media, translations and deliveries (CASCADE).

        Rows that still point at a file on disk wait until the file is removed first, so no
        file is orphaned. Usage rows have no FK on purpose and stay for the quota (0003).
        """
        with_file = select(MessageMedia.message_id).where(MessageMedia.storage_path.is_not(None))
        old = (
            select(Message.id)
            .where(
                Message.created_at < func.now() - timedelta(days=retention_days),
                Message.id.not_in(with_file),
            )
            .order_by(Message.id)
            .limit(limit)
            .scalar_subquery()
        )
        result = await self._s.execute(
            delete(Message).where(Message.id.in_(old)).execution_options(synchronize_session=False)
        )
        return _rowcount(result)

    async def delete_old_jobs(self, retention_days: int, limit: int) -> int:
        """Dispatched outbox rows past the retention; pending and failed rows stay."""
        old = (
            select(OutboxJob.id)
            .where(
                OutboxJob.status == OutboxStatus.DISPATCHED,
                OutboxJob.created_at < func.now() - timedelta(days=retention_days),
            )
            .order_by(OutboxJob.id)
            .limit(limit)
            .scalar_subquery()
        )
        result = await self._s.execute(
            delete(OutboxJob)
            .where(OutboxJob.id.in_(old))
            .execution_options(synchronize_session=False)
        )
        return _rowcount(result)
