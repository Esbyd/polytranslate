"""Translation worker rules with a fake store (FR-028..FR-035, DEC-03, DEC-05, NFR-009).

No database, no network: the store is an in-memory fake and the engine is ``MockProvider``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from structlog.testing import capture_logs

from polytranslate.db.models import OutboxStatus, TranslationStatus
from polytranslate.jobs import kinds
from polytranslate.jobs.outcome import JobOutcome
from polytranslate.jobs.retry import RetryPolicy
from polytranslate.translation.base import CostUnit, Price, ProviderError
from polytranslate.translation.gateway import GatewayResult, TranslationGateway
from polytranslate.translation.providers import MockProvider
from polytranslate.translation.quota import (
    GlobalLimits,
    QuotaLimits,
    QuotaReservation,
    QuotaState,
    UsageTotals,
    decide_reservation,
)
from polytranslate.translation.worker import (
    JobRef,
    TranslationContext,
    TranslationWorker,
    WorkerConfig,
)

# Built by concatenation so it is easy to spot if it ever leaks into a log line.
SECRET_TEXT = "private-" + "message-body"
NOW = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
JOB_ID = 41
USER = 7
MESSAGE = 99
FAST_RETRY = RetryPolicy(base_s=0.01, max_s=0.02, jitter=0.0)
EXPENSIVE = Price(CostUnit.CHAR, Decimal(1_000_000))  # 1 USD per character


def _job(**overrides: object) -> JobRef:
    values: dict[str, object] = {
        "job_id": JOB_ID,
        "kind": kinds.TRANSLATE_MESSAGE,
        "status": OutboxStatus.PENDING,
        "attempts": 1,
        "user_id": USER,
        "message_id": MESSAGE,
    }
    values.update(overrides)
    return JobRef(**values)  # type: ignore[arg-type]


def _ctx(**overrides: object) -> TranslationContext:
    values: dict[str, object] = {
        "user_id": USER,
        "message_id": MESSAGE,
        "text": SECRET_TEXT,
        "is_deleted": False,
        "settings_version": 1,
        "source_lang": None,
        "variant": "standard",
        "allow_third_party": False,
        "cache_scope": f"user:{USER}",
        "target_langs": ("de", "fr"),
        "finished_langs": frozenset(),
        "quota_override": QuotaLimits(),
        "usage": UsageTotals(),
    }
    values.update(overrides)
    return TranslationContext(**values)  # type: ignore[arg-type]


@dataclass
class FakeStore:
    job: JobRef | None = field(default_factory=_job)
    ctx: TranslationContext | None = field(default_factory=_ctx)
    results: dict[str, GatewayResult] = field(default_factory=dict)
    usage: list[str] = field(default_factory=list)
    statuses: dict[str, tuple[TranslationStatus, str]] = field(default_factory=dict)
    media_only: list[str] = field(default_factory=list)
    job_events: list[tuple[str, str]] = field(default_factory=list)
    retry_delays: list[float] = field(default_factory=list)
    reserved: dict[tuple[int, str], Decimal] = field(default_factory=dict)
    other_jobs: dict[int, JobRef] = field(default_factory=dict)
    billed: list[Decimal] = field(default_factory=list)
    released: list[str] = field(default_factory=list)

    async def load_job(self, job_id: int) -> JobRef | None:
        if self.job is not None and self.job.job_id == job_id:
            return self.job
        return self.other_jobs.get(job_id)

    async def load_context(
        self, user_id: int, message_id: int, *, now: datetime, shared_cache_enabled: bool
    ) -> TranslationContext | None:
        assert now == NOW
        return self.ctx

    async def save_result(
        self,
        ctx: TranslationContext,
        lang: str,
        result: GatewayResult,
        *,
        job_id: int,
        record_usage: bool,
    ) -> None:
        self.reserved.pop((job_id, lang), None)  # settled: estimate replaced by real cost
        self.results[lang] = result
        if record_usage:
            self.usage.append(lang)
            self.billed.append(result.cost_usd)

    def totals(self) -> UsageTotals:
        """Like the DB: real usage plus every open reservation."""
        used = self.ctx.usage if self.ctx is not None else UsageTotals()
        for cost in (*self.billed, *self.reserved.values()):
            used = used.plus(cost)
        return used

    async def reserve_quota(
        self,
        ctx: TranslationContext,
        lang: str,
        *,
        job_id: int,
        cost_usd: Decimal,
        limits: QuotaLimits,
        warn_ratio: Decimal,
        now: datetime,
        global_limits: GlobalLimits | None = None,
    ) -> QuotaReservation:
        assert now == NOW
        self.reserved.pop((job_id, lang), None)  # a retry replaces its own reservation
        decision = decide_reservation(
            limits, self.totals(), cost_usd=cost_usd, warn_ratio=warn_ratio
        )
        if decision.check.state is not QuotaState.BLOCKED:
            self.reserved[job_id, lang] = cost_usd
        return decision

    async def release_quota(self, ctx: TranslationContext, lang: str, *, job_id: int) -> None:
        self.reserved.pop((job_id, lang), None)
        self.released.append(lang)

    async def save_status(
        self, ctx: TranslationContext, lang: str, status: TranslationStatus, error_code: str
    ) -> None:
        self.statuses[lang] = (status, error_code)

    async def save_media_only(self, ctx: TranslationContext, lang: str) -> None:
        self.media_only.append(lang)

    async def complete_job(self, job_id: int) -> bool:
        self.job_events.append(("complete", ""))
        return True

    async def retry_job(self, job_id: int, *, delay_s: float, error_code: str) -> bool:
        self.job_events.append(("retry", error_code))
        self.retry_delays.append(delay_s)
        return True

    async def fail_job(self, job_id: int, *, error_code: str) -> bool:
        self.job_events.append(("fail", error_code))
        return True


def _worker(store: FakeStore, *engines: MockProvider, **config: object) -> TranslationWorker:
    cfg = WorkerConfig(retry=FAST_RETRY, **config)  # type: ignore[arg-type]
    gateway = TranslationGateway(list(engines) or [MockProvider()])
    return TranslationWorker(store, gateway, config=cfg, clock=lambda: NOW)


async def test_every_target_language_is_translated_and_billed() -> None:
    store = FakeStore()
    engine = MockProvider()
    assert await _worker(store, engine).handle(JOB_ID) is JobOutcome.DONE
    assert sorted(store.results) == ["de", "fr"]
    assert store.results["fr"].text == f"[fr] {SECRET_TEXT}"
    assert store.usage == ["de", "fr"]
    assert store.job_events == [("complete", "")]
    assert len(engine.calls) == 2


async def test_finished_languages_are_not_translated_twice() -> None:
    store = FakeStore(ctx=_ctx(finished_langs=frozenset({"de"})))
    engine = MockProvider()
    assert await _worker(store, engine).handle(JOB_ID) is JobOutcome.DONE
    assert list(store.results) == ["fr"]
    assert len(engine.calls) == 1


@pytest.mark.parametrize(
    ("ctx", "code"),
    [
        (_ctx(text=None), "no_text"),
        (_ctx(text="   "), "no_text"),
        (_ctx(is_deleted=True), "source_deleted"),
    ],
)
async def test_nothing_to_translate_is_skipped_without_engine(
    ctx: TranslationContext, code: str
) -> None:
    store = FakeStore(ctx=ctx)
    engine = MockProvider()
    assert await _worker(store, engine).handle(JOB_ID) is JobOutcome.DONE
    assert store.statuses == {
        "de": (TranslationStatus.SKIPPED, code),
        "fr": (TranslationStatus.SKIPPED, code),
    }
    assert engine.calls == []
    assert store.job_events == [("complete", "")]


async def test_missing_job() -> None:
    store = FakeStore(job=None)
    assert await _worker(store).handle(JOB_ID) is JobOutcome.MISSING
    assert store.job_events == []


@pytest.mark.parametrize("status", [OutboxStatus.DONE, OutboxStatus.FAILED])
async def test_finished_job_is_left_alone(status: OutboxStatus) -> None:
    store = FakeStore(job=_job(status=status))
    assert await _worker(store).handle(JOB_ID) is JobOutcome.ALREADY_FINISHED
    assert store.job_events == []
    assert store.results == {}


@pytest.mark.parametrize(
    "job", [_job(kind="unknown.kind"), _job(user_id=None), _job(message_id=None)]
)
async def test_invalid_job_is_failed(job: JobRef) -> None:
    store = FakeStore(job=job)
    assert await _worker(store).handle(JOB_ID) is JobOutcome.FAILED
    assert store.job_events == [("fail", "bad_job")]


async def test_gone_message_completes_the_job() -> None:
    store = FakeStore(ctx=None)
    assert await _worker(store).handle(JOB_ID) is JobOutcome.DONE
    assert store.job_events == [("complete", "")]


async def test_count_limit_blocks_the_next_language() -> None:
    store = FakeStore()
    worker = _worker(store, default_limits=QuotaLimits(daily_count=1))
    assert await worker.handle(JOB_ID) is JobOutcome.DONE
    assert list(store.results) == ["de"]
    assert store.statuses == {"fr": (TranslationStatus.SKIPPED, "quota_daily_count")}


async def test_user_override_replaces_the_default_limit() -> None:
    store = FakeStore(ctx=_ctx(quota_override=QuotaLimits(daily_count=5)))
    worker = _worker(store, default_limits=QuotaLimits(daily_count=1))
    assert await worker.handle(JOB_ID) is JobOutcome.DONE
    assert sorted(store.results) == ["de", "fr"]


async def test_cost_limit_blocks_before_the_engine_is_called() -> None:
    store = FakeStore()
    engine = MockProvider(price=EXPENSIVE)
    worker = _worker(store, engine, default_limits=QuotaLimits(daily_usd=Decimal(1)))
    assert await worker.handle(JOB_ID) is JobOutcome.DONE
    assert store.statuses["de"] == (TranslationStatus.SKIPPED, "quota_daily_usd")
    assert engine.calls == []


async def test_near_the_limit_a_warning_is_logged() -> None:
    store = FakeStore(ctx=_ctx(target_langs=("de",), usage=UsageTotals(day_count=8)))
    worker = _worker(store, default_limits=QuotaLimits(daily_count=10))
    with capture_logs() as logs:
        assert await worker.handle(JOB_ID) is JobOutcome.DONE
    assert any(e["event"] == "quota_warn" and e["limit"] == "daily_count" for e in logs)


async def test_temporary_failure_schedules_a_retry() -> None:
    store = FakeStore()
    engine = MockProvider(error=ProviderError("http_503", retryable=True))
    assert await _worker(store, engine).handle(JOB_ID) is JobOutcome.RETRY
    assert store.job_events == [("retry", "all_providers_failed")]
    assert len(store.retry_delays) == 1
    assert store.retry_delays[0] > 0
    assert store.statuses == {}
    # S-11: a failed call gives its reservation back, nothing stays held.
    assert store.released == ["de", "fr"]
    assert store.reserved == {}


async def test_reservation_is_settled_by_the_real_usage() -> None:
    store = FakeStore()
    assert await _worker(store).handle(JOB_ID) is JobOutcome.DONE
    assert store.reserved == {}
    assert store.released == []
    assert store.totals().day_count == 2  # two real rows, no leftover estimate


async def test_open_reservation_of_another_worker_counts_against_the_limit() -> None:
    """S-11: a parallel translator's estimate is held, so this one cannot spend it too."""
    store = FakeStore(ctx=_ctx(target_langs=("de",)))
    store.reserved[JOB_ID + 1, "fr"] = Decimal(0)  # another job of the user is mid-call
    worker = _worker(store, default_limits=QuotaLimits(daily_count=1))
    assert await worker.handle(JOB_ID) is JobOutcome.DONE
    assert store.statuses == {"de": (TranslationStatus.SKIPPED, "quota_daily_count")}
    assert store.results == {}


async def test_parallel_jobs_cannot_overspend_the_limit() -> None:
    """S-11: two workers of the same user, run concurrently, share one limit of three."""
    store = FakeStore(ctx=_ctx(target_langs=("de", "fr", "es", "it")))
    limits = QuotaLimits(daily_count=3)
    store.other_jobs[JOB_ID + 1] = _job(job_id=JOB_ID + 1)
    first, second = _worker(store, default_limits=limits), _worker(store, default_limits=limits)
    await asyncio.gather(first.handle(JOB_ID), second.handle(JOB_ID + 1))
    assert store.totals().day_count == 3
    assert len(store.usage) == 3
    assert store.reserved == {}


async def test_unexpected_engine_error_releases_the_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore(ctx=_ctx(target_langs=("de",)))
    worker = _worker(store)

    async def boom(_request: object) -> GatewayResult:
        raise RuntimeError("engine crashed")

    monkeypatch.setattr(TranslationGateway, "translate", lambda _self, request: boom(request))
    with pytest.raises(RuntimeError):
        await worker.handle(JOB_ID)
    assert store.released == ["de"]
    assert store.reserved == {}


async def test_last_attempt_marks_remaining_languages_failed() -> None:
    store = FakeStore(job=_job(attempts=3))
    engine = MockProvider(error=ProviderError("http_503", retryable=True))
    assert await _worker(store, engine, max_attempts=3).handle(JOB_ID) is JobOutcome.FAILED
    assert store.statuses == {
        "de": (TranslationStatus.FAILED, "all_providers_failed"),
        "fr": (TranslationStatus.FAILED, "all_providers_failed"),
    }
    assert store.job_events == [("fail", "all_providers_failed")]


async def test_permanent_failure_fails_the_language_not_the_job() -> None:
    store = FakeStore()
    engine = MockProvider(error=ProviderError("http_400", retryable=False))
    assert await _worker(store, engine).handle(JOB_ID) is JobOutcome.DONE
    assert store.statuses["de"] == (TranslationStatus.FAILED, "all_providers_failed")
    assert store.job_events == [("complete", "")]


async def test_same_language_passthrough_is_not_billed() -> None:
    store = FakeStore(ctx=_ctx(source_lang="de"))
    assert await _worker(store).handle(JOB_ID) is JobOutcome.DONE
    assert store.results["de"].text == SECRET_TEXT
    assert store.usage == ["fr"]


async def test_third_party_engine_needs_permission() -> None:
    store = FakeStore()
    external = MockProvider("cloud", self_hosted=False)
    assert await _worker(store, external).handle(JOB_ID) is JobOutcome.DONE
    assert store.statuses["de"] == (TranslationStatus.FAILED, "no_allowed_provider")
    assert external.calls == []

    allowed = FakeStore(ctx=replace(_ctx(), allow_third_party=True))
    assert await _worker(allowed, external).handle(JOB_ID) is JobOutcome.DONE
    assert sorted(allowed.results) == ["de", "fr"]


async def test_message_text_never_reaches_the_logs() -> None:
    failing = FakeStore(job=_job(attempts=8))
    engine = MockProvider(error=ProviderError("http_503", retryable=True))
    with capture_logs() as logs:
        await _worker(FakeStore()).handle(JOB_ID)
        await _worker(failing, engine).handle(JOB_ID)
    assert logs
    assert SECRET_TEXT not in repr(logs)


def test_worker_config_is_validated() -> None:
    with pytest.raises(ValueError, match="max_attempts"):
        WorkerConfig(max_attempts=0)
