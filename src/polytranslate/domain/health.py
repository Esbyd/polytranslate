"""Pipeline health rules (Phase 9, SRS section 12: monitoring and admin alerts).

Pure code. A :class:`HealthSnapshot` (counts read from PostgreSQL) is checked against
:class:`Thresholds`; :class:`AlertTracker` then decides which admin messages to send: an alert
fires only after it held for ``confirm_checks`` checks in a row, repeats only after a cooldown,
and its recovery is announced once.

A snapshot holds counts and ages only: never message text, chat ids or user ids.
"""

from __future__ import annotations

import enum
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final


class AlertKind(enum.StrEnum):
    DATABASE = "database_unreachable"
    OUTBOX_BACKLOG = "outbox_backlog"  # pending jobs wait too long: relay or Redis is down
    OUTBOX_STALLED = "outbox_stalled"  # dispatched jobs never requeued: the relay is down
    JOBS_FAILED = "jobs_failed"  # jobs dead-lettered recently
    DELIVERIES_FAILED = "deliveries_failed"  # deliveries that failed for good recently
    LISTENER_UNSERVED = "listener_unserved"  # active users without a live listener lease
    QUOTA_BLOCKED = "quota_blocked"  # users whose translations hit a quota limit recently


@dataclass(frozen=True, slots=True)
class HealthSnapshot:
    outbox: Mapping[str, int] = field(default_factory=dict)  # job count per status
    oldest_pending_s: int | None = None  # age of the oldest due pending job
    stalled_dispatched: int = 0
    failed_jobs_recent: int = 0
    failed_deliveries_recent: int = 0
    retrying_deliveries: int = 0
    unserved_users: int = 0
    quota_blocked_users: int = 0  # distinct users with a ``skipped/quota_*`` translation recently

    def as_dict(self) -> dict[str, object]:
        return {
            "outbox": dict(sorted(self.outbox.items())),
            "oldest_pending_s": self.oldest_pending_s,
            "stalled_dispatched": self.stalled_dispatched,
            "failed_jobs_recent": self.failed_jobs_recent,
            "failed_deliveries_recent": self.failed_deliveries_recent,
            "retrying_deliveries": self.retrying_deliveries,
            "unserved_users": self.unserved_users,
            "quota_blocked_users": self.quota_blocked_users,
        }


@dataclass(frozen=True, slots=True)
class Thresholds:
    backlog_s: float = 300.0
    # The relay requeues unacknowledged jobs after 900 s (RelayConfig.ack_timeout_s); a job
    # still dispatched after twice that means no relay is running.
    stalled_after_s: float = 1800.0
    recent_window_s: float = 3600.0
    failed_jobs: int = 1
    failed_deliveries: int = 10
    unserved_users: int = 1
    quota_blocked_users: int = 1

    def __post_init__(self) -> None:
        if min(self.backlog_s, self.stalled_after_s, self.recent_window_s) <= 0:
            raise ValueError("backlog_s, stalled_after_s and recent_window_s must be positive")
        counts = (
            self.failed_jobs, self.failed_deliveries, self.unserved_users, self.quota_blocked_users
        )  # fmt: skip
        if min(counts) < 1:
            raise ValueError("count thresholds must be >= 1")


def evaluate(snapshot: HealthSnapshot | None, th: Thresholds) -> dict[AlertKind, int]:
    """Alert conditions that hold now, with the value that triggered each.

    ``None`` means the snapshot could not be read (PostgreSQL away).
    """
    if snapshot is None:
        return {AlertKind.DATABASE: 1}
    active: dict[AlertKind, int] = {}
    if snapshot.oldest_pending_s is not None and snapshot.oldest_pending_s >= th.backlog_s:
        active[AlertKind.OUTBOX_BACKLOG] = snapshot.oldest_pending_s
    if snapshot.stalled_dispatched > 0:
        active[AlertKind.OUTBOX_STALLED] = snapshot.stalled_dispatched
    if snapshot.failed_jobs_recent >= th.failed_jobs:
        active[AlertKind.JOBS_FAILED] = snapshot.failed_jobs_recent
    if snapshot.failed_deliveries_recent >= th.failed_deliveries:
        active[AlertKind.DELIVERIES_FAILED] = snapshot.failed_deliveries_recent
    if snapshot.unserved_users >= th.unserved_users:
        active[AlertKind.LISTENER_UNSERVED] = snapshot.unserved_users
    if snapshot.quota_blocked_users >= th.quota_blocked_users:
        active[AlertKind.QUOTA_BLOCKED] = snapshot.quota_blocked_users
    return active


@dataclass(frozen=True, slots=True)
class Notice:
    kind: AlertKind
    value: int = 0
    resolved: bool = False


class AlertTracker:
    def __init__(self, *, cooldown_s: float, confirm_checks: int = 2) -> None:
        if cooldown_s <= 0 or confirm_checks < 1:
            raise ValueError("cooldown_s must be positive and confirm_checks >= 1")
        self._cooldown_s = cooldown_s
        self._confirm = confirm_checks
        self._streak: dict[AlertKind, int] = {}
        self._sent_at: dict[AlertKind, float] = {}  # alerts announced and not yet resolved

    @property
    def firing(self) -> frozenset[AlertKind]:
        return frozenset(self._sent_at)

    def update(self, active: Mapping[AlertKind, int], now: float) -> list[Notice]:
        # Without the database nothing else is known: leave the other alerts as they are.
        kinds = (AlertKind.DATABASE,) if AlertKind.DATABASE in active else tuple(AlertKind)
        notices: list[Notice] = []
        for kind in kinds:
            if kind not in active:
                self._streak.pop(kind, None)
                if self._sent_at.pop(kind, None) is not None:
                    notices.append(Notice(kind, resolved=True))
                continue
            streak = self._streak.get(kind, 0) + 1
            self._streak[kind] = streak
            if streak < self._confirm:
                continue
            last = self._sent_at.get(kind)
            if last is None or now - last >= self._cooldown_s:
                self._sent_at[kind] = now
                notices.append(Notice(kind, active[kind]))
        return notices


# Admin texts (Persian, the project's admin language). Counts only, never internal details.
_TEXT: Final[dict[AlertKind, str]] = {
    AlertKind.DATABASE: "پایگاه داده در دسترس نیست؛ پایش نمی‌تواند وضعیت را بخواند.",
    AlertKind.OUTBOX_BACKLOG: (
        "صف کارها عقب افتاده است: قدیمی‌ترین کار {value} ثانیه منتظر مانده. "
        "سرویس relay و Redis را بررسی کنید."
    ),
    AlertKind.OUTBOX_STALLED: (
        "{value} کار ارسال‌شده بی‌پاسخ مانده و دوباره صف نشده است. سرویس relay را بررسی کنید."
    ),
    AlertKind.JOBS_FAILED: (
        "{value} کار اخیراً برای همیشه شکست خورده است (failed). دستور outbox-status را اجرا کنید."
    ),
    AlertKind.DELIVERIES_FAILED: (
        "{value} ارسال به گروه‌های مقصد اخیراً شکست خورده است. سرویس deliverer را بررسی کنید."
    ),
    AlertKind.LISTENER_UNSERVED: (
        "{value} کاربر فعال listener زنده‌ای ندارند. سرویس listener را بررسی کنید."
    ),
    AlertKind.QUOTA_BLOCKED: (
        "ترجمهٔ {value} کاربر اخیراً به سقف سهمیه رسیده و رد شده است. "
        "سقف سهمیهٔ کاربران و هزینهٔ موتورهای ترجمه را بررسی کنید."
    ),
}


def format_notice(notice: Notice) -> str:
    if notice.resolved:
        return f"✅ [{notice.kind.value}] برطرف شد."
    return f"⚠️ [{notice.kind.value}] " + _TEXT[notice.kind].format(value=notice.value)
