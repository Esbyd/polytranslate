"""Outbox relay: PostgreSQL ``job_outbox`` -> Taskiq broker (ADR-0003, NFR-008..NFR-010).

* Pending rows are claimed with ``FOR UPDATE SKIP LOCKED``; several relays never block each
  other and never publish the same row twice at the same time.
* A row becomes ``dispatched`` only in the same transaction that published it. If publishing
  fails (Redis down), the row stays ``pending`` and is retried with backoff and jitter.
* A dispatched row that no worker acknowledged within ``ack_timeout_s`` (Redis lost the message,
  a worker crashed) is put back to ``pending``; after ``max_attempts`` it is dead-lettered as
  ``failed``. Delivery is at-least-once; workers are idempotent (NFR-009).

The broker message carries only the outbox row id, never message text or secrets.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final, Protocol

from polytranslate.core.logging import get_logger
from polytranslate.db.engine import SessionFactory, system_scope
from polytranslate.db.pipeline import OutboxRepository
from polytranslate.jobs import kinds
from polytranslate.jobs.retry import RetryPolicy

log = get_logger("polytranslate.relay")


class Publisher(Protocol):
    async def publish(self, kind: str, job_id: int) -> None:
        """Hand the job to the broker; raise on failure."""


_BROKER_RETRY: Final = RetryPolicy(base_s=2.0, max_s=300.0)


@dataclass(frozen=True, slots=True)
class RelayConfig:
    batch: int = 100
    poll_every_s: float = 1.0
    ack_timeout_s: float = 900.0
    max_attempts: int = 8
    retry: RetryPolicy = _BROKER_RETRY  # frozen, so sharing one instance is safe

    def __post_init__(self) -> None:
        if self.batch < 1 or self.max_attempts < 1:
            raise ValueError("batch and max_attempts must be >= 1")


@dataclass(frozen=True, slots=True)
class RelayStats:
    published: int = 0
    postponed: int = 0
    requeued: int = 0
    failed: int = 0


class OutboxRelay:
    def __init__(
        self,
        factory: SessionFactory,
        publisher: Publisher,
        *,
        config: RelayConfig | None = None,
    ) -> None:
        self._factory = factory
        self._publisher = publisher
        self._config = config or RelayConfig()
        self._broker_failures = 0

    async def run_once(self) -> RelayStats:
        cfg = self._config
        async with system_scope(self._factory) as scope:
            repo = OutboxRepository(scope)
            requeued, failed = await repo.requeue_stale(
                ack_timeout_s=cfg.ack_timeout_s, max_attempts=cfg.max_attempts
            )
        published = postponed = 0
        async with system_scope(self._factory) as scope:
            repo = OutboxRepository(scope)
            for job in await repo.claim(cfg.batch):
                try:
                    await self._publisher.publish(job.kind, job.id)
                except Exception as exc:  # noqa: BLE001 - any broker error: retry later
                    self._broker_failures += 1
                    delay = cfg.retry.delay(self._broker_failures)
                    repo.postpone(job, delay_s=delay, error_code=type(exc).__name__)
                    postponed += 1
                else:
                    repo.mark_dispatched(job)
                    published += 1
            await scope.session.flush()
        if published:
            self._broker_failures = 0
        stats = RelayStats(published, postponed, requeued, failed)
        if published or postponed or requeued or failed:
            log.info(
                "relay_batch", published=published, postponed=postponed,
                requeued=requeued, failed=failed,
            )  # fmt: skip
        return stats

    async def run(self, stop: asyncio.Event) -> None:
        log.info("relay_started")
        while not stop.is_set():
            try:
                stats = await self.run_once()
            except Exception:  # noqa: BLE001 - PostgreSQL unreachable: wait and try again
                log.warning("relay_db_unavailable")
                stats = RelayStats()
            if stats.published >= self._config.batch:
                continue  # more work is waiting
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), self._config.poll_every_s)


class TaskiqPublisher:
    """Publishes to a Taskiq broker by task name, without importing the worker code."""

    def __init__(self, broker: Any, *, labels: dict[str, Any] | None = None) -> None:
        self._broker = broker
        self._labels = labels or {}

    async def publish(self, kind: str, job_id: int) -> None:
        from taskiq.kicker import AsyncKicker  # noqa: PLC0415 - only the relay needs taskiq

        # Typed as Any: an AsyncKicker built by name has no known signature (kiq(*Never)).
        kicker: Any = AsyncKicker(kind, self._broker, dict(self._labels))
        await kicker.kiq(job_id)


class RoutingPublisher:
    """Sends each job kind to its own queue (:func:`polytranslate.jobs.kinds.queue_for`), so a
    translator never receives a delivery job and the other way round."""

    def __init__(self, publishers: dict[str, Publisher]) -> None:
        self._publishers = dict(publishers)

    async def publish(self, kind: str, job_id: int) -> None:
        queue = kinds.queue_for(kind)  # ValueError for an unknown kind: the row is postponed
        publisher = self._publishers.get(queue)
        if publisher is None:
            raise LookupError(f"no publisher for queue {queue}")
        await publisher.publish(kind, job_id)


def redis_broker(url: str, *, queue_name: str = kinds.QUEUE_TRANSLATION) -> Any:
    from taskiq_redis import ListQueueBroker  # noqa: PLC0415

    return ListQueueBroker(url=url, queue_name=queue_name)


PublisherFactory = Callable[[], Publisher]
