"""Admin alerts through the bot (Phase 9, SRS section 12).

The monitor runs inside the bot process (it already holds the bot token and the egress
network). Every ``every_s`` it reads :class:`HealthSnapshot` counts from PostgreSQL, applies the
rules of :mod:`polytranslate.domain.health` and sends each new alert and each recovery to every
``ADMIN_IDS`` user in a private chat. With no admins configured it only logs.

Liveness of the other containers is covered by their heartbeat healthchecks and the watchdog;
the monitor sees what those cannot: a pipeline that runs but does not move.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Protocol

from polytranslate.core.logging import get_logger
from polytranslate.db.engine import SessionFactory, system_scope
from polytranslate.db.health import HealthRepository
from polytranslate.delivery.bot import BotApi
from polytranslate.domain.health import (
    AlertTracker,
    HealthSnapshot,
    Notice,
    Thresholds,
    evaluate,
    format_notice,
)

log = get_logger("polytranslate.monitor")


class HealthSource(Protocol):
    async def snapshot(self, thresholds: Thresholds) -> HealthSnapshot: ...


class DbHealthSource:
    def __init__(self, factory: SessionFactory) -> None:
        self._factory = factory

    async def snapshot(self, thresholds: Thresholds) -> HealthSnapshot:
        async with system_scope(self._factory) as scope:
            return await HealthRepository(scope).snapshot(thresholds)


@dataclass(frozen=True, slots=True)
class MonitorConfig:
    every_s: float = 60.0
    cooldown_s: float = 3600.0
    confirm_checks: int = 2  # a condition must hold this many checks in a row
    thresholds: Thresholds = field(default_factory=Thresholds)

    def __post_init__(self) -> None:
        if self.every_s <= 0:
            raise ValueError("every_s must be positive")


class Monitor:
    def __init__(
        self,
        source: HealthSource,
        bot: BotApi,
        admin_ids: Iterable[int],
        config: MonitorConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._source = source
        self._bot = bot
        self._admins = tuple(sorted(set(admin_ids)))
        self._config = config or MonitorConfig()
        self._clock = clock
        self._tracker = AlertTracker(
            cooldown_s=self._config.cooldown_s, confirm_checks=self._config.confirm_checks
        )

    async def check(self) -> list[Notice]:
        """One check; returns the notices it sent (or would have sent without admins)."""
        snapshot: HealthSnapshot | None
        try:
            snapshot = await self._source.snapshot(self._config.thresholds)
        except Exception as exc:  # noqa: BLE001 - any failure to read is "database away"
            log.warning("monitor_snapshot_failed", error_type=type(exc).__name__)
            snapshot = None
        notices = self._tracker.update(evaluate(snapshot, self._config.thresholds), self._clock())
        for notice in notices:
            event = "alert_resolved" if notice.resolved else "alert"
            log.warning(event, kind=notice.kind.value, value=notice.value)
            await self._notify(format_notice(notice))
        return notices

    async def _notify(self, text: str) -> None:
        for admin in self._admins:
            try:
                await self._bot.send_text(admin, text)
            except Exception as exc:  # noqa: BLE001 - one admin's chat must not block the rest
                log.warning("alert_send_failed", error_type=type(exc).__name__)

    async def run(self, stop: asyncio.Event) -> None:
        log.info("monitor_started", admins=len(self._admins), every_s=self._config.every_s)
        while not stop.is_set():
            await self.check()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), self._config.every_s)
        log.info("monitor_stopped")


def render_status(
    snapshot: HealthSnapshot, thresholds: Thresholds, *, check: bool
) -> tuple[str, int]:
    """Output and exit code of ``polytranslate outbox-status``."""
    alerts = evaluate(snapshot, thresholds)
    body = {
        "health": snapshot.as_dict(),
        "alerts": {kind.value: value for kind, value in sorted(alerts.items())},
    }
    return json.dumps(body, indent=2), (1 if check and alerts else 0)
