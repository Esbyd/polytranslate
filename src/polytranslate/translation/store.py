"""PostgreSQL side of the translation worker (ADR-0009, ADR-0012).

Job rows are read and finished in system scope (they are infrastructure). Everything about the
message and its owner is read and written in *tenant* scope, so RLS limits the worker to the
job owner's rows even if a job pointed at someone else's message.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from polytranslate.db.engine import SessionFactory, SystemScope, Tenant, system_scope, tenant_scope
from polytranslate.db.models import (
    Message,
    OutboxJob,
    PrivatePolicy,
    SourceChat,
    Translation,
    TranslationStatus,
    TranslationUsage,
    User,
    UserQuota,
    UserSettings,
    UserSource,
    UserTargetLanguage,
)
from polytranslate.db.pipeline import OutboxRepository
from polytranslate.jobs import kinds
from polytranslate.translation.cache import choose_scope
from polytranslate.translation.gateway import GatewayResult
from polytranslate.translation.quota import QuotaLimits, UsageTotals, period_starts
from polytranslate.translation.worker import JobRef, TranslationContext

_DEFAULT_VARIANT = "standard"
_ZERO = Decimal(0)


class DbTranslationStore:
    def __init__(self, factory: SessionFactory) -> None:
        self._factory = factory

    # ------------------------------------------------------------------ jobs (system scope)
    async def load_job(self, job_id: int) -> JobRef | None:
        async with system_scope(self._factory) as scope:
            job = await OutboxRepository(scope).get(job_id)
            if job is None:
                return None
            message_id = job.payload.get("message_id") if isinstance(job.payload, dict) else None
            valid_id = isinstance(message_id, int) and not isinstance(message_id, bool)
            return JobRef(
                job_id=job.id,
                kind=job.kind,
                status=job.status,
                attempts=job.attempts,
                user_id=job.user_id,
                message_id=message_id if valid_id else None,
            )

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

    # ------------------------------------------------------------------ tenant data
    async def load_context(
        self, user_id: int, message_id: int, *, now: datetime, shared_cache_enabled: bool
    ) -> TranslationContext | None:
        async with tenant_scope(self._factory, user_id) as tenant:
            s = tenant.session
            row = (
                await s.execute(
                    select(Message, SourceChat.username, SourceChat.is_protected)
                    .join(
                        UserSource,
                        (UserSource.user_id == Message.user_id)
                        & (UserSource.id == Message.user_source_id),
                    )
                    .join(SourceChat, SourceChat.id == UserSource.source_chat_id)
                    .where(Message.id == message_id, Message.user_id == user_id)
                )
            ).first()
            user = await s.get(User, user_id)
            if row is None or user is None:
                return None
            message, username, is_protected = row
            settings = await s.get(UserSettings, user_id)
            settings_version = settings.settings_version if settings else 1
            is_public = username is not None
            private_policy = settings.private_policy if settings else PrivatePolicy.SELF_HOSTED_ONLY
            consented = (
                private_policy is PrivatePolicy.ANY_PROVIDER
                and user.third_party_consent_at is not None
            )
            langs = tuple(
                await s.scalars(
                    select(UserTargetLanguage.lang)
                    .where(UserTargetLanguage.user_id == user_id)
                    .order_by(UserTargetLanguage.position)
                )
            )
            finished = frozenset(
                await s.scalars(
                    select(Translation.target_lang).where(
                        Translation.user_id == user_id,
                        Translation.message_id == message_id,
                        Translation.settings_version == settings_version,
                        Translation.status != TranslationStatus.PENDING,
                    )
                )
            )
            return TranslationContext(
                user_id=user_id,
                message_id=message_id,
                text=message.text,
                is_deleted=message.is_deleted,
                settings_version=settings_version,
                source_lang=settings.source_lang_hint if settings else None,
                variant=settings.quality_profile if settings else _DEFAULT_VARIANT,
                # C-9: public, unprotected posts may go to a third-party engine; anything else
                # only with the user's explicit consent.
                allow_third_party=(is_public and not is_protected) or consented,
                cache_scope=choose_scope(
                    user_id=user_id,
                    is_public=is_public,
                    is_protected=is_protected,
                    admin_allows_shared=shared_cache_enabled,
                    user_allows_shared=settings.shared_cache if settings else True,
                ),
                target_langs=langs,
                finished_langs=finished,
                quota_override=await _quota_override(tenant),
                usage=await _usage_totals(tenant, now),
                has_media=message.has_media,
            )

    async def save_result(
        self,
        ctx: TranslationContext,
        lang: str,
        result: GatewayResult,
        *,
        job_id: int,
        record_usage: bool,
    ) -> None:
        async with tenant_scope(self._factory, ctx.user_id) as tenant:
            translation_id = await _upsert_translation(
                tenant, ctx, lang, TranslationStatus.DONE,
                text=result.text, provider=result.provider, model=result.model, error_code=None,
            )  # fmt: skip
            # None: another worker already finished this language - never bill it twice.
            if translation_id is None:
                return
            await _enqueue_delivery(tenant, translation_id)
            if not record_usage:
                return
            tenant.session.add(
                TranslationUsage(
                    user_id=ctx.user_id,
                    translation_id=translation_id,
                    job_id=job_id,
                    provider=result.provider,
                    model=result.model,
                    target_lang=lang,
                    input_units=result.input_units,
                    output_units=result.output_units,
                    cost_usd=result.cost_usd,
                    cached=result.cached,
                )
            )

    async def save_status(
        self, ctx: TranslationContext, lang: str, status: TranslationStatus, error_code: str
    ) -> None:
        async with tenant_scope(self._factory, ctx.user_id) as tenant:
            await _upsert_translation(
                tenant, ctx, lang, status, text=None, provider=None, model=None,
                error_code=error_code[:64],
            )  # fmt: skip

    async def save_media_only(self, ctx: TranslationContext, lang: str) -> None:
        """Phase 8: a ``done`` row without text, so the delivery reposts the media."""
        async with tenant_scope(self._factory, ctx.user_id) as tenant:
            translation_id = await _upsert_translation(
                tenant, ctx, lang, TranslationStatus.DONE,
                text=None, provider=None, model=None, error_code=None,
            )  # fmt: skip
            if translation_id is not None:
                await _enqueue_delivery(tenant, translation_id)


async def _enqueue_delivery(tenant: Tenant, translation_id: int) -> None:
    """Phase 6: the finished translation is delivered by its own job, queued in the same
    transaction (ADR-0003); the dedup key keeps it to one job per translation."""
    await tenant.session.execute(
        pg_insert(OutboxJob)
        .values(
            user_id=tenant.user_id,
            kind=kinds.DELIVER_TRANSLATION,
            payload={"translation_id": translation_id},
            dedup_key=kinds.dedup_key(kinds.DELIVER_TRANSLATION, translation_id),
        )
        .on_conflict_do_nothing(index_elements=["dedup_key"])
    )


async def _upsert_translation(
    tenant: Tenant,
    ctx: TranslationContext,
    lang: str,
    status: TranslationStatus,
    *,
    text: str | None,
    provider: str | None,
    model: str | None,
    error_code: str | None,
) -> int | None:
    """Insert or update the row; a ``done`` row is final and is never overwritten."""
    values = {
        "status": status,
        "text": text,
        "provider": provider,
        "model": model,
        "error_code": error_code,
    }
    insert_stmt = pg_insert(Translation).values(
        user_id=ctx.user_id,
        message_id=ctx.message_id,
        target_lang=lang,
        settings_version=ctx.settings_version,
        **values,
    )
    upsert = insert_stmt.on_conflict_do_update(
        index_elements=["message_id", "target_lang", "settings_version"],
        set_={**values, "updated_at": func.now()},
        where=Translation.status != TranslationStatus.DONE,
    ).returning(Translation.id)
    row_id: int | None = await tenant.session.scalar(upsert)
    return row_id


async def _quota_override(tenant: Tenant) -> QuotaLimits:
    row = await tenant.session.get(UserQuota, tenant.user_id)
    if row is None:
        return QuotaLimits()
    return QuotaLimits(
        daily_count=row.daily_count,
        monthly_count=row.monthly_count,
        daily_usd=row.daily_usd,
        monthly_usd=row.monthly_usd,
    )


async def _usage_totals(tenant: Tenant, now: datetime) -> UsageTotals:
    day_start, month_start = period_starts(now)
    in_day = TranslationUsage.created_at >= day_start
    row = (
        await tenant.session.execute(
            select(
                func.count(),
                func.count().filter(in_day),
                func.coalesce(func.sum(TranslationUsage.cost_usd), _ZERO),
                func.coalesce(func.sum(TranslationUsage.cost_usd).filter(in_day), _ZERO),
            ).where(
                TranslationUsage.user_id == tenant.user_id,
                TranslationUsage.created_at >= month_start,
            )
        )
    ).one()
    month_count, day_count, month_usd, day_usd = row
    return UsageTotals(
        day_count=int(day_count),
        month_count=int(month_count),
        day_usd=Decimal(day_usd),
        month_usd=Decimal(month_usd),
    )


__all__ = ["DbTranslationStore", "SystemScope"]
