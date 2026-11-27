"""Translation Gateway: routing, fallback, cache, budget and limits (FR-030, FR-031, NFR-021).

The gateway is the only place that knows about engines (ADR-0012). For one request it:

1. refuses text longer than ``max_input_chars`` (NFR-021);
2. keeps only engines the request may use: third-party engines need ``allow_third_party``
   (C-9, SRS section 10: private content never leaves our infrastructure without a policy);
3. answers from the cache when any eligible engine already translated the same input;
4. tries the engines in the configured order. An engine whose estimated cost is above the
   remaining budget is skipped, so fallback stays inside the budget (SRS section 10);
5. protects links and mentions, splits long text at natural boundaries and puts a timeout
   on every call.

Errors carry short codes only; message text is never logged.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from polytranslate.core.errors import PolyTranslateError
from polytranslate.core.logging import get_logger
from polytranslate.domain.messages import normalize_text
from polytranslate.translation.base import (
    CostUnit,
    Provider,
    ProviderError,
    ProviderOutput,
    TranslationRequest,
)
from polytranslate.translation.cache import CachedTranslation, TranslationCache, cache_key
from polytranslate.translation.providers import libre_lang
from polytranslate.translation.text import protect, restore, split_text

log = get_logger("polytranslate.translation.gateway")

PASSTHROUGH: Final = "passthrough"  # source and target language are the same
_ZERO: Final = Decimal(0)


@dataclass(frozen=True, slots=True)
class GatewayConfig:
    max_input_chars: int = 20_000
    timeout_s: float = 30.0
    cache_ttl_s: int = 7 * 24 * 3600

    def __post_init__(self) -> None:
        if self.max_input_chars < 1 or self.timeout_s <= 0 or self.cache_ttl_s < 0:
            raise ValueError("invalid gateway limits")


@dataclass(frozen=True, slots=True)
class GatewayRequest:
    text: str
    target_lang: str
    cache_scope: str  # see translation.cache.choose_scope
    source_lang: str | None = None
    variant: str = "standard"  # user settings that change the output (quality profile)
    allow_third_party: bool = False
    budget_usd: Decimal | None = None  # None: no budget limit


@dataclass(frozen=True, slots=True)
class GatewayResult:
    text: str
    provider: str
    model: str
    detected_source_lang: str | None
    input_units: int
    output_units: int
    cost_usd: Decimal
    cached: bool
    failures: tuple[str, ...] = ()  # "<provider>:<code>" of engines tried before


class TranslationFailedError(PolyTranslateError):
    """No engine produced a translation. ``retryable``: a later attempt may succeed."""

    def __init__(self, code: str, *, retryable: bool, failures: Sequence[str] = ()) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.failures = tuple(failures)


def estimate_units(provider: Provider, text: str) -> tuple[int, int]:
    """Billed units before the call: characters for MT engines; for LLMs an upper bound."""
    chars = len(text)
    if provider.price.unit is CostUnit.CHAR:
        return chars, 0
    return chars, chars  # a token is at least one character in practice


class TranslationGateway:
    def __init__(
        self,
        providers: Sequence[Provider],
        *,
        cache: TranslationCache | None = None,
        config: GatewayConfig | None = None,
    ) -> None:
        if not providers:
            raise ValueError("at least one provider is required")
        names = [p.name for p in providers]
        if len(names) != len(set(names)):
            raise ValueError("provider names must be unique")
        self._providers = tuple(providers)
        self._cache = cache
        self._config = config or GatewayConfig()

    @property
    def providers(self) -> tuple[Provider, ...]:
        return self._providers

    def eligible(self, *, allow_third_party: bool) -> list[Provider]:
        return [p for p in self._providers if p.self_hosted or allow_third_party]

    def estimate_cost(self, text: str, *, allow_third_party: bool) -> Decimal:
        """Cost of the first engine the request would use; zero when none is eligible."""
        for provider in self.eligible(allow_third_party=allow_third_party):
            return provider.price.cost(*estimate_units(provider, text))
        return _ZERO

    async def translate(self, request: GatewayRequest) -> GatewayResult:
        text = normalize_text(request.text)
        if not text:
            raise TranslationFailedError("empty_text", retryable=False)
        if len(text) > self._config.max_input_chars:
            raise TranslationFailedError("input_too_long", retryable=False)
        source = request.source_lang
        if source and libre_lang(source) == libre_lang(request.target_lang):
            return GatewayResult(text, PASSTHROUGH, PASSTHROUGH, source, 0, 0, _ZERO, False)

        providers = self.eligible(allow_third_party=request.allow_third_party)
        if not providers:
            raise TranslationFailedError("no_allowed_provider", retryable=False)

        keys = {p.name: self._key(request, text, p) for p in providers}
        for provider in providers:
            hit = await self._cache_get(keys[provider.name])
            if hit is not None:
                return GatewayResult(
                    hit.text, provider.name, provider.model, hit.detected_source_lang,
                    0, 0, _ZERO, True,
                )  # fmt: skip

        failures: list[str] = []
        retryable = False
        for provider in providers:
            estimate = provider.price.cost(*estimate_units(provider, text))
            if request.budget_usd is not None and estimate > request.budget_usd:
                failures.append(f"{provider.name}:budget")
                continue
            try:
                result = await self._call(provider, text, request)
            except ProviderError as exc:
                failures.append(f"{provider.name}:{exc.code}")
                retryable = retryable or exc.retryable
                log.warning("provider_failed", provider=provider.name, code=exc.code,
                            retryable=exc.retryable)  # fmt: skip
                continue
            await self._cache_set(
                keys[provider.name], CachedTranslation(result.text, result.detected_source_lang)
            )
            return GatewayResult(
                text=result.text,
                provider=provider.name,
                model=provider.model,
                detected_source_lang=result.detected_source_lang,
                input_units=result.input_units or 0,
                output_units=result.output_units or 0,
                cost_usd=provider.price.cost(result.input_units or 0, result.output_units or 0),
                cached=False,
                failures=tuple(failures),
            )
        only_budget = all(item.endswith(":budget") for item in failures)
        code = "budget_exceeded" if only_budget else "all_providers_failed"
        raise TranslationFailedError(code, retryable=retryable, failures=failures)

    async def aclose(self) -> None:
        for provider in self._providers:
            await provider.aclose()

    # ------------------------------------------------------------------ helpers
    def _key(self, request: GatewayRequest, text: str, provider: Provider) -> str:
        return cache_key(
            scope=request.cache_scope,
            text=text,
            source_lang=request.source_lang,
            target_lang=request.target_lang,
            provider=provider.name,
            model=provider.model,
            variant=request.variant,
        )

    async def _cache_get(self, key: str) -> CachedTranslation | None:
        return None if self._cache is None else await self._cache.get(key)

    async def _cache_set(self, key: str, value: CachedTranslation) -> None:
        if self._cache is not None:
            await self._cache.set(key, value, self._config.cache_ttl_s)

    async def _call(self, provider: Provider, text: str, request: GatewayRequest) -> ProviderOutput:
        protected = protect(text)
        parts: list[str] = []
        detected: str | None = None
        input_units = output_units = 0
        for piece, separator in split_text(protected.text, provider.max_chars):
            if not piece.strip():
                parts.append(piece + separator)
                continue
            try:
                async with asyncio.timeout(self._config.timeout_s):
                    output = await provider.translate(
                        TranslationRequest(piece, request.target_lang, request.source_lang)
                    )
            except TimeoutError:
                raise ProviderError("timeout", retryable=True) from None
            estimated_in, estimated_out = estimate_units(provider, piece)
            input_units += estimated_in if output.input_units is None else output.input_units
            output_units += estimated_out if output.output_units is None else output.output_units
            detected = detected or output.detected_source_lang
            parts.append(output.text + separator)
        return ProviderOutput(
            text=restore("".join(parts), protected.items),
            detected_source_lang=detected,
            input_units=input_units,
            output_units=output_units,
        )
