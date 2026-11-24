# ADR-0003: Taskiq instead of Celery (documented deviation from the SRS)

* **Status:** Accepted
* **Date:** 2026-11-24
* **References:** SRS Annex A (names Celery), NFR-008, NFR-009, Phase 0 report §3.3 and §4,
  decision **P0-05**

## Context

The SRS technology list names Celery 5 as the task queue. Phase 0 found a mismatch:

* All I/O in this system is asyncio: aiogram 3, Telethon, asyncpg/SQLAlchemy async, httpx
  provider clients.
* Celery workers are synchronous. Running async code inside them needs a persistent event loop
  per worker process, plus a careful bridge (`asyncio.run` per task breaks pooled connections
  and Telethon/aiogram clients). That workaround is a known source of subtle bugs.
* NFR-008 requires that no job is lost when Redis is lost. With either queue, durability has to
  come from PostgreSQL anyway: the transactional outbox described in Phase 0 §3.3.

P0-05 delegated the choice to the engineering agent, which chose Taskiq.

## Decision

* Use **Taskiq** with a **Redis broker** (`taskiq-redis`) for translation, delivery and
  maintenance jobs. Tasks are native `async def` functions that share the same event loop and
  connection pools as the rest of the process.
* Redis is a **transport only**. The source of truth for each job is the `job_outbox` table in
  PostgreSQL, written in the same transaction as the domain change. The outbox relay publishes
  rows with `FOR UPDATE SKIP LOCKED` and republishes rows that have not been acknowledged.
* Delivery is **at-least-once**. Every task is idempotent through the unique keys defined in Phase 0
  §5 (`messages`, `translations`, `deliveries`). Exactly-once is not claimed (NFR-009).
* Retries, backoff and dead-lettering are implemented in our own task wrapper on top of the
  outbox (attempt count, `next_attempt_at`, `last_error`), not with broker-specific retry
  features. A change of broker therefore does not change retry semantics.
* Periodic jobs (TTL cleanup, quota counter rollover, outbox sweeper) use the Taskiq scheduler
  with a Redis lock, so only one scheduler instance acts at a time.
* Dependencies are added in Phase 4, when the first task exists. Phase 1 only reserves the
  `jobs/` package and Redis.

## Consequences

* **Positive:** one async programming model across the codebase. No sync/async bridge. Tests
  can run tasks in-process with Taskiq's in-memory broker.
* **Negative / risks:**
  * Taskiq has a smaller ecosystem and community than Celery, and no Flower equivalent. We
    rely on our own metrics and outbox queries for monitoring (Phase 9).
  * Its API has changed between minor versions. The version is pinned in `uv.lock` and
    upgrades are deliberate.
  * Fewer production references. This is mitigated by keeping Taskiq behind a thin internal
    interface (`jobs.enqueue(...)`, task decorator) and by keeping durability in PostgreSQL.
* **Reversibility:** because the outbox owns durability and retries, moving back to Celery (or
  to another broker) means changing only the relay and the worker entrypoint, not the domain
  code.
* SRS Annex A should be updated in its next version to say "Taskiq (see ADR-0003)" instead of
  Celery.

## Alternatives considered

* **Celery 5 with a persistent loop per worker:** works, but it adds a bridge layer that every
  async client must respect. Retry and acknowledgement semantics still need the outbox for
  NFR-008. Rejected as more complex for no durability gain.
* **arq:** async and simple, but in maintenance mode and Redis-only. Rejected.
* **Dramatiq:** sync-first, so it has the same bridge problem as Celery.
* **PostgreSQL-only queue (worker polling the outbox):** fewest moving parts. Rejected for v1
  because per-chat rate limiting and fan-out to many workers are simpler with a broker. It
  remains the fallback if Redis turns out to be a liability.
