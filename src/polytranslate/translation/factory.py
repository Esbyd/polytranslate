"""Build engines and the gateway from configuration (ADR-0012)."""

from __future__ import annotations

from typing import Any

from polytranslate.core.config import Settings
from polytranslate.translation.base import CostUnit, Price, Provider
from polytranslate.translation.cache import RedisCache, TranslationCache
from polytranslate.translation.gateway import GatewayConfig, TranslationGateway
from polytranslate.translation.providers import LibreTranslateProvider, MockProvider, OllamaProvider
from polytranslate.translation.quota import GlobalLimits, QuotaLimits


def build_providers(settings: Settings) -> list[Provider]:
    """Engines in the configured fallback order; validation already happened in Settings."""
    providers: list[Provider] = []
    for name in settings.translation_providers:
        if name == "mock":
            providers.append(MockProvider())
        elif name == "libretranslate":
            if settings.libretranslate_url is None:  # pragma: no cover - Settings refuses this
                raise ValueError("LIBRETRANSLATE_URL is not set")
            providers.append(
                LibreTranslateProvider(
                    settings.libretranslate_url,
                    api_key=settings.libretranslate_api_key,
                    price=Price(CostUnit.CHAR, settings.libretranslate_usd_per_m_chars),
                    timeout_s=settings.translation_timeout_s,
                )
            )
        elif name == "ollama":
            if settings.ollama_url is None or settings.ollama_model is None:
                raise ValueError("OLLAMA_URL and OLLAMA_MODEL are required")
            providers.append(
                OllamaProvider(
                    settings.ollama_url,
                    settings.ollama_model,
                    max_chars=settings.ollama_max_chars,
                    num_ctx=settings.ollama_num_ctx,
                    timeout_s=settings.translation_timeout_s,
                )
            )
        else:  # pragma: no cover - Settings refuses unknown names
            raise ValueError(f"unknown provider: {name}")
    return providers


def build_gateway(settings: Settings, *, redis_client: Any | None = None) -> TranslationGateway:
    cache: TranslationCache | None = None if redis_client is None else RedisCache(redis_client)
    return TranslationGateway(
        build_providers(settings),
        cache=cache,
        config=GatewayConfig(
            max_input_chars=settings.translation_max_input_chars,
            timeout_s=settings.translation_timeout_s,
            cache_ttl_s=settings.translation_cache_ttl_s,
        ),
    )


def default_limits(settings: Settings) -> QuotaLimits:
    return QuotaLimits(
        daily_count=settings.quota_daily_count,
        monthly_count=settings.quota_monthly_count,
        daily_usd=settings.quota_daily_usd,
        monthly_usd=settings.quota_monthly_usd,
    )


def global_limits(settings: Settings) -> GlobalLimits:
    return GlobalLimits(
        daily_usd=settings.quota_global_daily_usd,
        monthly_usd=settings.quota_global_monthly_usd,
    )
