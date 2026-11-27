"""Finishing outbox rows from a worker (system scope, ADR-0003, ADR-0009)."""

from __future__ import annotations

from polytranslate.db.engine import SessionFactory, system_scope
from polytranslate.db.pipeline import OutboxRepository


class OutboxJobRows:
    """Base for worker stores: complete, retry or dead-letter the job row."""

    def __init__(self, factory: SessionFactory) -> None:
        self._factory = factory

    async def complete_job(self, job_id: int) -> bool:
        async with system_scope(self._factory) as scope:
            return await OutboxRepository(scope).complete(job_id)

    async def retry_job(self, job_id: int, *, delay_s: float, error_code: str) -> bool:
        async with system_scope(self._factory) as scope:
            return await OutboxRepository(scope).retry_later(
                job_id, delay_s=delay_s, error_code=error_code
            )

    async def fail_job(self, job_id: int, *, error_code: str) -> bool:
        async with system_scope(self._factory) as scope:
            return await OutboxRepository(scope).fail(job_id, error_code=error_code)
