"""TTL cleanup of temporary media and old pipeline rows (DEC-04, NFR-015, S-12).

One janitor process is enough; running two is harmless (every step is idempotent). Each round:

1. removes files whose TTL has passed and clears their rows (stored -> deleted);
2. gives up on media still pending after the TTL (failed / expired);
3. deletes messages past the retention (CASCADE: media rows, translations, deliveries) and
   dispatched outbox rows past the retention, in small batches;
4. sweeps files on the volume that no row points to any more, older than the TTL.

Rules are tested with a fake store; :class:`DbJanitorStore` is the PostgreSQL implementation.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from typing import Protocol

from polytranslate.core.logging import get_logger
from polytranslate.db.engine import SessionFactory, system_scope
from polytranslate.db.media import JanitorRepository
from polytranslate.media.storage import MediaStorage

log = get_logger("polytranslate.janitor")


@dataclass(frozen=True, slots=True)
class JanitorConfig:
    media_ttl_s: int = 24 * 3600
    retention_days: int = 30
    every_s: float = 300.0
    batch: int = 500
    max_batches: int = 20  # per step and round, so one round never runs for long

    def __post_init__(self) -> None:
        if self.media_ttl_s < 1 or self.retention_days < 1 or self.every_s <= 0:
            raise ValueError("media_ttl_s, retention_days and every_s must be positive")
        if self.batch < 1 or self.max_batches < 1:
            raise ValueError("batch and max_batches must be positive")


@dataclass(slots=True)
class CleanupReport:
    files_removed: int = 0
    files_missing: int = 0
    media_expired: int = 0
    messages_deleted: int = 0
    jobs_deleted: int = 0
    orphans_removed: int = 0
    errors: list[str] = field(default_factory=list)


class JanitorStore(Protocol):
    async def expired_files(self, limit: int) -> list[tuple[int, str]]: ...
    async def forget_file(self, media_id: int) -> None: ...
    async def expire_pending(self, ttl_s: int) -> int: ...
    async def delete_old_messages(self, retention_days: int, limit: int) -> int: ...
    async def delete_old_jobs(self, retention_days: int, limit: int) -> int: ...


class Janitor:
    def __init__(
        self, store: JanitorStore, storage: MediaStorage, config: JanitorConfig | None = None
    ) -> None:
        self._store = store
        self._storage = storage
        self._config = config or JanitorConfig()

    async def run(self, stop: asyncio.Event) -> None:
        log.info("janitor_started", every_s=self._config.every_s)
        while not stop.is_set():
            report = await self.run_once()
            log.info(
                "janitor_round", files_removed=report.files_removed,
                files_missing=report.files_missing, media_expired=report.media_expired,
                messages_deleted=report.messages_deleted, jobs_deleted=report.jobs_deleted,
                orphans_removed=report.orphans_removed, errors=report.errors,
            )  # fmt: skip
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), self._config.every_s)
        log.info("janitor_stopped")

    async def run_once(self) -> CleanupReport:
        """One cleanup round. A failing step is logged and skipped; the next round retries."""
        report = CleanupReport()
        steps = (
            ("files", self._expire_files),
            ("pending", self._expire_pending),
            ("messages", self._delete_messages),
            ("jobs", self._delete_jobs),
            ("orphans", self._sweep_orphans),
        )
        for name, step in steps:
            try:
                await step(report)
            except Exception:  # noqa: BLE001 - e.g. PostgreSQL or the volume briefly away
                log.warning("janitor_step_failed", step=name)
                report.errors.append(name)
        return report

    async def _expire_files(self, report: CleanupReport) -> None:
        cfg = self._config
        for _ in range(cfg.max_batches):
            rows = await self._store.expired_files(cfg.batch)
            for media_id, path in rows:
                try:
                    removed = await self._storage.remove(path)
                except ValueError:
                    removed = False  # a path outside the volume is never touched, only cleared
                if removed:
                    report.files_removed += 1
                else:
                    report.files_missing += 1
                await self._store.forget_file(media_id)
            if len(rows) < cfg.batch:
                return

    async def _expire_pending(self, report: CleanupReport) -> None:
        report.media_expired += await self._store.expire_pending(self._config.media_ttl_s)

    async def _delete_messages(self, report: CleanupReport) -> None:
        cfg = self._config
        for _ in range(cfg.max_batches):
            deleted = await self._store.delete_old_messages(cfg.retention_days, cfg.batch)
            report.messages_deleted += deleted
            if deleted < cfg.batch:
                return

    async def _delete_jobs(self, report: CleanupReport) -> None:
        cfg = self._config
        for _ in range(cfg.max_batches):
            deleted = await self._store.delete_old_jobs(cfg.retention_days, cfg.batch)
            report.jobs_deleted += deleted
            if deleted < cfg.batch:
                return

    async def _sweep_orphans(self, report: CleanupReport) -> None:
        # Twice the TTL: a file the database still knows always expires through step 1 first.
        older_than = 2 * self._config.media_ttl_s
        report.orphans_removed += await asyncio.to_thread(
            self._storage.sweep, older_than_s=older_than
        )


class DbJanitorStore:
    """Every call is its own short system-scope transaction."""

    def __init__(self, factory: SessionFactory) -> None:
        self._factory = factory

    async def expired_files(self, limit: int) -> list[tuple[int, str]]:
        async with system_scope(self._factory) as scope:
            return await JanitorRepository(scope).expired_files(limit)

    async def forget_file(self, media_id: int) -> None:
        async with system_scope(self._factory) as scope:
            await JanitorRepository(scope).forget_file(media_id)

    async def expire_pending(self, ttl_s: int) -> int:
        async with system_scope(self._factory) as scope:
            return await JanitorRepository(scope).expire_pending(ttl_s)

    async def delete_old_messages(self, retention_days: int, limit: int) -> int:
        async with system_scope(self._factory) as scope:
            return await JanitorRepository(scope).delete_old_messages(retention_days, limit)

    async def delete_old_jobs(self, retention_days: int, limit: int) -> int:
        async with system_scope(self._factory) as scope:
            return await JanitorRepository(scope).delete_old_jobs(retention_days, limit)
