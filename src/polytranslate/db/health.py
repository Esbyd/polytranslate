"""Read-only health counts for monitoring (Phase 9, SRS section 12).

System scope, counts and ages only: nothing here returns message text or ids. All times are the
database clock.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import exists, func, select

from polytranslate.db.engine import SystemScope
from polytranslate.db.models import (
    Delivery,
    DeliveryStatus,
    ListenerLease,
    OutboxJob,
    OutboxStatus,
    SessionStatus,
    TelegramSession,
    Translation,
    TranslationStatus,
    User,
    UserSource,
    UserStatus,
)
from polytranslate.domain.health import HealthSnapshot, Thresholds


class HealthRepository:
    def __init__(self, scope: SystemScope) -> None:
        self._s = scope.session

    async def _count(self, query: Any) -> int:
        return int(await self._s.scalar(query) or 0)

    async def snapshot(self, th: Thresholds) -> HealthSnapshot:
        now = func.now()
        recent = now - timedelta(seconds=th.recent_window_s)

        rows = await self._s.execute(
            select(OutboxJob.status, func.count()).group_by(OutboxJob.status)
        )
        outbox = {OutboxStatus(status).value: int(count) for status, count in rows.all()}

        oldest = await self._s.scalar(
            select(func.extract("epoch", now - func.min(OutboxJob.available_at))).where(
                OutboxJob.status == OutboxStatus.PENDING, OutboxJob.available_at <= now
            )
        )
        stalled = await self._count(
            select(func.count())
            .select_from(OutboxJob)
            .where(
                OutboxJob.status == OutboxStatus.DISPATCHED,
                OutboxJob.dispatched_at < now - timedelta(seconds=th.stalled_after_s),
            )
        )
        # job_outbox has no updated_at. A job fails right after its last dispatch (worker) or
        # ack timeout (relay), so the later of available_at / dispatched_at dates the failure.
        failed_at = func.greatest(
            OutboxJob.available_at, func.coalesce(OutboxJob.dispatched_at, OutboxJob.available_at)
        )
        failed_jobs = await self._count(
            select(func.count())
            .select_from(OutboxJob)
            .where(OutboxJob.status == OutboxStatus.FAILED, failed_at >= recent)
        )
        failed_deliveries = await self._count(
            select(func.count())
            .select_from(Delivery)
            .where(Delivery.status == DeliveryStatus.FAILED, Delivery.updated_at >= recent)
        )
        retrying = await self._count(
            select(func.count())
            .select_from(Delivery)
            .where(Delivery.status == DeliveryStatus.RETRYING)
        )
        # Same rule as the listener's ShardDirectory, minus a live lease.
        unserved = await self._count(
            select(func.count())
            .select_from(User)
            .where(
                User.status == UserStatus.ACTIVE,
                exists().where(
                    TelegramSession.user_id == User.id,
                    TelegramSession.status == SessionStatus.ACTIVE,
                ),
                exists().where(UserSource.user_id == User.id, UserSource.is_active.is_(True)),
                ~exists().where(ListenerLease.user_id == User.id, ListenerLease.expires_at > now),
            )
        )
        # DEC-05: the worker marks a translation ``skipped/quota_<limit>`` when a limit stops it.
        quota_blocked = await self._count(
            select(func.count(func.distinct(Translation.user_id))).where(
                Translation.status == TranslationStatus.SKIPPED,
                Translation.error_code.like("quota\\_%"),
                Translation.updated_at >= recent,
            )
        )
        return HealthSnapshot(
            outbox=outbox,
            oldest_pending_s=None if oldest is None else round(float(oldest)),
            stalled_dispatched=stalled,
            failed_jobs_recent=failed_jobs,
            failed_deliveries_recent=failed_deliveries,
            retrying_deliveries=retrying,
            unserved_users=unserved,
            quota_blocked_users=quota_blocked,
        )
