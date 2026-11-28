"""Monitoring rules and admin alerts (Phase 9): domain.health and the Monitor."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from polytranslate.domain.health import (
    AlertKind,
    AlertTracker,
    HealthSnapshot,
    Notice,
    Thresholds,
    evaluate,
    format_notice,
)
from polytranslate.monitoring import Monitor, MonitorConfig, render_status

TH = Thresholds(backlog_s=300, failed_jobs=1, failed_deliveries=10, unserved_users=1)


def test_healthy_snapshot_raises_nothing() -> None:
    snap = HealthSnapshot(outbox={"done": 50, "pending": 3}, oldest_pending_s=12)
    assert evaluate(snap, TH) == {}


def test_each_rule_fires_at_its_threshold() -> None:
    snap = HealthSnapshot(
        oldest_pending_s=300,
        stalled_dispatched=2,
        failed_jobs_recent=1,
        failed_deliveries_recent=10,
        unserved_users=3,
        quota_blocked_users=2,
    )
    assert evaluate(snap, TH) == {
        AlertKind.OUTBOX_BACKLOG: 300,
        AlertKind.OUTBOX_STALLED: 2,
        AlertKind.JOBS_FAILED: 1,
        AlertKind.DELIVERIES_FAILED: 10,
        AlertKind.LISTENER_UNSERVED: 3,
        AlertKind.QUOTA_BLOCKED: 2,
    }
    below = HealthSnapshot(oldest_pending_s=299, failed_deliveries_recent=9)
    assert evaluate(below, TH) == {}


def test_unreadable_snapshot_is_a_database_alert() -> None:
    assert evaluate(None, TH) == {AlertKind.DATABASE: 1}


def test_thresholds_are_validated() -> None:
    with pytest.raises(ValueError, match="positive"):
        Thresholds(backlog_s=0)
    with pytest.raises(ValueError, match=">= 1"):
        Thresholds(failed_jobs=0)
    with pytest.raises(ValueError, match=">= 1"):
        Thresholds(quota_blocked_users=0)


def test_tracker_confirms_then_cools_down_then_resolves() -> None:
    tracker = AlertTracker(cooldown_s=100, confirm_checks=2)
    active = {AlertKind.OUTBOX_BACKLOG: 400}
    assert tracker.update(active, now=0) == []  # first sighting: not confirmed yet
    assert tracker.update(active, now=10) == [Notice(AlertKind.OUTBOX_BACKLOG, 400)]
    assert tracker.update(active, now=50) == []  # inside the cooldown
    assert tracker.update({AlertKind.OUTBOX_BACKLOG: 900}, now=111) == [
        Notice(AlertKind.OUTBOX_BACKLOG, 900)
    ]
    assert tracker.firing == {AlertKind.OUTBOX_BACKLOG}
    assert tracker.update({}, now=120) == [Notice(AlertKind.OUTBOX_BACKLOG, resolved=True)]
    assert tracker.update({}, now=130) == []  # recovery is announced once
    assert tracker.firing == frozenset()


def test_tracker_ignores_a_single_blip() -> None:
    tracker = AlertTracker(cooldown_s=100, confirm_checks=2)
    assert tracker.update({AlertKind.JOBS_FAILED: 1}, now=0) == []
    assert tracker.update({}, now=10) == []  # never announced, so no recovery either
    assert tracker.update({AlertKind.JOBS_FAILED: 1}, now=20) == []


def test_database_outage_keeps_other_alerts_unchanged() -> None:
    tracker = AlertTracker(cooldown_s=1000, confirm_checks=1)
    tracker.update({AlertKind.LISTENER_UNSERVED: 2}, now=0)
    notices = tracker.update({AlertKind.DATABASE: 1}, now=10)
    assert notices == [Notice(AlertKind.DATABASE, 1)]  # no false "listener resolved"
    assert tracker.firing == {AlertKind.DATABASE, AlertKind.LISTENER_UNSERVED}
    notices = tracker.update({AlertKind.LISTENER_UNSERVED: 2}, now=20)
    assert notices == [Notice(AlertKind.DATABASE, resolved=True)]


def test_every_alert_has_a_text_without_internals() -> None:
    for kind in AlertKind:
        text = format_notice(Notice(kind, 7))
        assert text.startswith("⚠️")
        assert kind.value in text
        assert "{" not in text
        assert "Traceback" not in text
    assert format_notice(Notice(AlertKind.DATABASE, resolved=True)).startswith("✅")


# --------------------------------------------------------------------------- Monitor
@dataclass
class FakeSource:
    snapshots: list[HealthSnapshot | Exception]
    calls: int = 0

    async def snapshot(self, thresholds: Thresholds) -> HealthSnapshot:
        item = self.snapshots[min(self.calls, len(self.snapshots) - 1)]
        self.calls += 1
        if isinstance(item, Exception):
            raise item
        return item


@dataclass
class FakeBot:
    sent: list[tuple[int, str]] = field(default_factory=list)
    broken: set[int] = field(default_factory=set)

    async def send_text(self, chat_id: int, text: str, **_: Any) -> int:
        if chat_id in self.broken:
            raise RuntimeError("blocked by user")
        self.sent.append((chat_id, text))
        return len(self.sent)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        self.now += 60
        return self.now


def _monitor(source: FakeSource, bot: FakeBot, admins: tuple[int, ...] = (11, 22)) -> Monitor:
    config = MonitorConfig(every_s=60, cooldown_s=3600, confirm_checks=2, thresholds=TH)
    return Monitor(source, bot, admins, config, clock=Clock())  # type: ignore[arg-type]


async def test_monitor_alerts_every_admin_and_announces_recovery() -> None:
    bad = HealthSnapshot(stalled_dispatched=4)
    source = FakeSource([bad, bad, HealthSnapshot()])
    bot = FakeBot()
    monitor = _monitor(source, bot)

    assert await monitor.check() == []
    assert await monitor.check() == [Notice(AlertKind.OUTBOX_STALLED, 4)]
    assert [chat for chat, _ in bot.sent] == [11, 22]
    assert "4" in bot.sent[0][1]

    assert await monitor.check() == [Notice(AlertKind.OUTBOX_STALLED, resolved=True)]
    assert bot.sent[-1][1].startswith("✅")


async def test_monitor_survives_database_errors_and_blocked_admins() -> None:
    source = FakeSource([OSError("connection refused")])
    bot = FakeBot(broken={11})
    monitor = _monitor(source, bot)
    await monitor.check()
    notices = await monitor.check()
    assert notices == [Notice(AlertKind.DATABASE, 1)]
    assert [chat for chat, _ in bot.sent] == [22]  # admin 11 failed, 22 still got it
    assert "connection refused" not in bot.sent[0][1]


async def test_monitor_without_admins_only_logs() -> None:
    source = FakeSource([HealthSnapshot(unserved_users=1)])
    bot = FakeBot()
    monitor = _monitor(source, bot, admins=())
    await monitor.check()
    assert await monitor.check() == [Notice(AlertKind.LISTENER_UNSERVED, 1)]
    assert bot.sent == []


def test_render_status_json_and_check_exit_code() -> None:
    healthy = HealthSnapshot(outbox={"pending": 1, "done": 9}, oldest_pending_s=5)
    text, code = render_status(healthy, TH, check=True)
    assert code == 0
    assert '"done": 9' in text
    assert '"alerts": {}' in text

    broken = HealthSnapshot(failed_jobs_recent=3)
    text, code = render_status(broken, TH, check=True)
    assert code == 1
    assert '"jobs_failed": 3' in text
    assert render_status(broken, TH, check=False)[1] == 0
