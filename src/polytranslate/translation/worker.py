"""Translation job handling (FR-028..FR-035, DEC-03, DEC-05, ADR-0012).

One outbox job translates one stored message version into every target language of its owner.
Each language is independent (DEC-03): its own row in ``translations``, its own usage record,
its own quota check. The worker is idempotent (NFR-009): languages already finished for the
same message version and settings version are never translated or billed twice.

* no text (media without caption, FR-035) -> the engine is not called; with media the language
  is marked done without text so the media is still delivered (Phase 8), otherwise
  ``skipped/no_text``;
* deleted source message -> ``skipped/source_deleted``;
* a limit reached (DEC-05) -> ``skipped/quota_<limit>``; near a limit a ``quota_warn`` event is
  logged (the bot message itself comes in Phase 7);
* a temporary engine failure -> the job is retried with backoff; after ``max_attempts`` the
  remaining languages become ``failed``.

Message text never appears in logs or errors.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Final, Protocol

from polytranslate.core.logging import get_logger
from polytranslate.db.models import OutboxStatus, TranslationStatus
from polytranslate.domain.messages import normalize_text
from polytranslate.jobs import kinds
from polytranslate.jobs.outcome import JobOutcome
from polytranslate.jobs.retry import RetryPolicy
from polytranslate.translation.gateway import (
    PASSTHROUGH,
    GatewayRequest,
    GatewayResult,
    TranslationFailedError,
    TranslationGateway,
)
from polytranslate.translation.quota import (
    GlobalLimits,
    QuotaLimits,
    QuotaReservation,
    QuotaState,
    UsageTotals,
)

log = get_logger("polytranslate.translation.worker")

_JOB_RETRY: Final = RetryPolicy(base_s=10.0, max_s=1800.0)


@dataclass(frozen=True, slots=True)
class JobRef:
    job_id: int
    kind: str
    status: OutboxStatus
    attempts: int
    user_id: int | None
    message_id: int | None


@dataclass(frozen=True, slots=True)
class TranslationContext:
    """Everything one job needs, read in a single tenant transaction."""

    user_id: int
    message_id: int
    text: str | None
    is_deleted: bool
    settings_version: int
    source_lang: str | None
    variant: str
    allow_third_party: bool
    cache_scope: str
    target_langs: tuple[str, ...]
    finished_langs: frozenset[str]
    quota_override: QuotaLimits
    usage: UsageTotals
    has_media: bool = False  # Phase 8: a message without text but with media is still delivered


class TranslationStore(Protocol):
    async def load_job(self, job_id: int) -> JobRef | None: ...

    async def load_context(
        self, user_id: int, message_id: int, *, now: datetime, shared_cache_enabled: bool
    ) -> TranslationContext | None: ...

    async def save_result(
        self,
        ctx: TranslationContext,
        lang: str,
        result: GatewayResult,
        *,
        job_id: int,
        record_usage: bool,
    ) -> None: ...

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
        """S-11: check the limits and hold ``cost_usd`` for ``lang`` in one atomic step."""

    async def release_quota(self, ctx: TranslationContext, lang: str, *, job_id: int) -> None:
        """Give an unused reservation back (the engine produced nothing)."""

    async def save_status(
        self, ctx: TranslationContext, lang: str, status: TranslationStatus, error_code: str
    ) -> None: ...

    async def save_media_only(self, ctx: TranslationContext, lang: str) -> None:
        """Phase 8: mark ``lang`` done without text and queue its delivery (media repost)."""

    async def complete_job(self, job_id: int) -> bool: ...

    async def retry_job(self, job_id: int, *, delay_s: float, error_code: str) -> bool: ...

    async def fail_job(self, job_id: int, *, error_code: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class WorkerConfig:
    default_limits: QuotaLimits = field(default_factory=QuotaLimits)
    warn_ratio: Decimal = Decimal("0.8")
    shared_cache_enabled: bool = True
    max_attempts: int = 8
    retry: RetryPolicy = _JOB_RETRY
    # --- Phase 9, S-11: economic DoS hardening, beyond the atomic per-user reservation ----
    global_limits: GlobalLimits = field(default_factory=GlobalLimits)
    # An operator-flipped stop: checked here, never in the database, so it still works when
    # the incident is the database itself and needs no migration or redeploy.
    kill_switch: bool = False

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")


def _utcnow() -> datetime:
    return datetime.now(UTC)


class TranslationWorker:
    def __init__(
        self,
        store: TranslationStore,
        gateway: TranslationGateway,
        *,
        config: WorkerConfig | None = None,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        self._store = store
        self._gateway = gateway
        self._config = config or WorkerConfig()
        self._clock = clock

    async def handle(self, job_id: int) -> JobOutcome:  # noqa: PLR0911 - one exit per case
        job = await self._store.load_job(job_id)
        if job is None:
            log.warning("job_missing", job_id=job_id)
            return JobOutcome.MISSING
        if job.status in {OutboxStatus.DONE, OutboxStatus.FAILED}:
            return JobOutcome.ALREADY_FINISHED
        if job.kind not in kinds.TRANSLATION or job.user_id is None or job.message_id is None:
            await self._store.fail_job(job_id, error_code="bad_job")
            log.error("job_invalid", job_id=job_id, kind=job.kind)
            return JobOutcome.FAILED

        ctx = await self._store.load_context(
            job.user_id,
            job.message_id,
            now=self._clock(),
            shared_cache_enabled=self._config.shared_cache_enabled,
        )
        if ctx is None:  # the message (or its user) is gone: nothing left to do
            await self._store.complete_job(job_id)
            return JobOutcome.DONE

        pending = [lang for lang in ctx.target_langs if lang not in ctx.finished_langs]
        if ctx.has_media and not ctx.is_deleted and not normalize_text(ctx.text):
            # Phase 8: media without caption is still delivered; no engine call, no usage.
            for lang in pending:
                await self._store.save_media_only(ctx, lang)
            await self._store.complete_job(job_id)
            log.info("media_only", job_id=job_id, languages=len(pending))
            return JobOutcome.DONE
        skip_code = self._skip_code(ctx)
        if skip_code is not None:
            for lang in pending:
                await self._store.save_status(ctx, lang, TranslationStatus.SKIPPED, skip_code)
            await self._store.complete_job(job_id)
            return JobOutcome.DONE

        retry_langs, retry_code = await self._translate_all(job, ctx, pending)
        return await self._conclude(job, ctx, pending, retry_langs, retry_code)

    # ------------------------------------------------------------------ helpers
    async def _conclude(
        self,
        job: JobRef,
        ctx: TranslationContext,
        pending: list[str],
        retry_langs: list[str],
        retry_code: str,
    ) -> JobOutcome:
        job_id = job.job_id
        if not retry_langs:
            await self._store.complete_job(job_id)
            log.info("job_done", job_id=job_id, languages=len(pending))
            return JobOutcome.DONE
        if job.attempts >= self._config.max_attempts:
            for lang in retry_langs:
                await self._store.save_status(ctx, lang, TranslationStatus.FAILED, retry_code)
            await self._store.fail_job(job_id, error_code=retry_code)
            log.error("job_failed", job_id=job_id, code=retry_code, attempts=job.attempts)
            return JobOutcome.FAILED
        delay = self._config.retry.delay(max(1, job.attempts))
        await self._store.retry_job(job_id, delay_s=delay, error_code=retry_code)
        log.warning("job_retry", job_id=job_id, code=retry_code, delay_s=round(delay, 1))
        return JobOutcome.RETRY

    @staticmethod
    def _skip_code(ctx: TranslationContext) -> str | None:
        if ctx.is_deleted:
            return "source_deleted"
        if not normalize_text(ctx.text):
            return "no_text"  # FR-035: media without caption never reaches an engine
        return None

    async def _translate_all(
        self, job: JobRef, ctx: TranslationContext, langs: list[str]
    ) -> tuple[list[str], str]:
        """Returns the languages that need another attempt and the last temporary error."""
        cfg = self._config
        limits = cfg.default_limits.overridden_by(ctx.quota_override)
        text = ctx.text or ""
        retry_langs: list[str] = []
        retry_code = ""
        for lang in langs:
            if cfg.kill_switch:
                # S-11: an operator-flipped stop. No reservation, no DB round trip: it must
                # work even when the incident is the database.
                await self._store.save_status(
                    ctx, lang, TranslationStatus.SKIPPED, "quota_kill_switch"
                )
                log.warning("quota_blocked", user_id=ctx.user_id, limit="kill_switch")
                continue
            estimate = self._gateway.estimate_cost(text, allow_third_party=ctx.allow_third_party)
            # S-11: check and reserve in one locked step, so parallel translators of the same
            # user cannot pass the same check and overspend the limit together. When a global
            # cap is configured, the store also serialises against every other user.
            reservation = await self._store.reserve_quota(
                ctx, lang, job_id=job.job_id, cost_usd=estimate, limits=limits,
                warn_ratio=cfg.warn_ratio, now=self._clock(), global_limits=cfg.global_limits,
            )  # fmt: skip
            check = reservation.check
            if check.state is QuotaState.BLOCKED:
                await self._store.save_status(
                    ctx, lang, TranslationStatus.SKIPPED, f"quota_{check.limit}"
                )
                log.warning("quota_blocked", user_id=ctx.user_id, limit=check.limit)
                continue
            if check.state is QuotaState.WARN:
                log.info("quota_warn", user_id=ctx.user_id, limit=check.limit)
            request = GatewayRequest(
                text=text,
                target_lang=lang,
                cache_scope=ctx.cache_scope,
                source_lang=ctx.source_lang,
                variant=ctx.variant,
                allow_third_party=ctx.allow_third_party,
                budget_usd=reservation.budget_usd,
            )
            try:
                result = await self._gateway.translate(request)
            except TranslationFailedError as exc:
                await self._store.release_quota(ctx, lang, job_id=job.job_id)
                if exc.retryable:
                    retry_langs.append(lang)
                    retry_code = exc.code
                    continue
                status = (
                    TranslationStatus.SKIPPED
                    if exc.code == "budget_exceeded"
                    else TranslationStatus.FAILED
                )
                await self._store.save_status(ctx, lang, status, exc.code)
                log.warning("translation_failed", user_id=ctx.user_id, code=exc.code,
                            failures=list(exc.failures))  # fmt: skip
                continue
            except Exception:
                # Unexpected: hand the estimate back; if even that fails, the TTL frees it.
                await self._store.release_quota(ctx, lang, job_id=job.job_id)
                raise
            # Settles the reservation: the estimate is replaced by the real usage row.
            await self._store.save_result(
                ctx, lang, result, job_id=job.job_id, record_usage=result.provider != PASSTHROUGH
            )
            log.info(
                "translation_done", user_id=ctx.user_id, provider=result.provider,
                cached=result.cached, cost_usd=str(result.cost_usd),
                fallbacks=len(result.failures),
            )  # fmt: skip
        return retry_langs, retry_code
