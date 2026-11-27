"""Translation gateway: fallback, cache, budget, third-party gate, timeouts (ADR-0012)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from polytranslate.translation.base import CostUnit, Price, ProviderError
from polytranslate.translation.cache import MemoryCache
from polytranslate.translation.gateway import (
    PASSTHROUGH,
    GatewayConfig,
    GatewayRequest,
    TranslationFailedError,
    TranslationGateway,
)
from polytranslate.translation.providers import MockProvider

# 1 USD per character: easy arithmetic in budget tests.
EXPENSIVE = Price(CostUnit.CHAR, Decimal(1_000_000))


def _request(text: str = "hello", **overrides: object) -> GatewayRequest:
    values: dict[str, object] = {"text": text, "target_lang": "de", "cache_scope": "user:1"}
    values.update(overrides)
    return GatewayRequest(**values)  # type: ignore[arg-type]


async def test_translates_with_first_engine() -> None:
    engine = MockProvider()
    result = await TranslationGateway([engine]).translate(_request())
    assert result.text == "[de] hello"
    assert (result.provider, result.model, result.cached) == ("mock", "echo", False)
    assert result.input_units == len("hello")
    assert result.failures == ()
    assert len(engine.calls) == 1


async def test_second_call_is_served_from_cache() -> None:
    engine = MockProvider()
    cache = MemoryCache()
    gateway = TranslationGateway([engine], cache=cache)
    first = await gateway.translate(_request())
    second = await gateway.translate(_request())
    assert len(engine.calls) == 1
    assert second.text == first.text
    assert second.cached is True
    assert second.cost_usd == 0
    assert len(cache) == 1
    stored = cache.keys()
    assert all("hello" not in key for key in stored)


async def test_cache_is_separate_per_scope() -> None:
    engine = MockProvider()
    gateway = TranslationGateway([engine], cache=MemoryCache())
    await gateway.translate(_request(cache_scope="user:1"))
    await gateway.translate(_request(cache_scope="user:2"))
    assert len(engine.calls) == 2


async def test_falls_back_to_next_engine() -> None:
    broken = MockProvider("a", error=ProviderError("http_503", retryable=True))
    good = MockProvider("b")
    result = await TranslationGateway([broken, good]).translate(_request())
    assert result.provider == "b"
    assert result.failures == ("a:http_503",)


async def test_all_engines_failed_is_retryable_if_any_failure_was() -> None:
    gateway = TranslationGateway(
        [
            MockProvider("a", error=ProviderError("http_400", retryable=False)),
            MockProvider("b", error=ProviderError("http_503", retryable=True)),
        ]
    )
    with pytest.raises(TranslationFailedError) as info:
        await gateway.translate(_request())
    assert info.value.code == "all_providers_failed"
    assert info.value.retryable is True
    assert info.value.failures == ("a:http_400", "b:http_503")


async def test_permanent_failures_are_not_retryable() -> None:
    gateway = TranslationGateway([MockProvider(error=ProviderError("http_400", retryable=False))])
    with pytest.raises(TranslationFailedError) as info:
        await gateway.translate(_request())
    assert info.value.retryable is False


@pytest.mark.parametrize(("text", "code"), [("   ", "empty_text"), ("x" * 11, "input_too_long")])
async def test_bad_input_never_reaches_an_engine(text: str, code: str) -> None:
    engine = MockProvider()
    gateway = TranslationGateway([engine], config=GatewayConfig(max_input_chars=10))
    with pytest.raises(TranslationFailedError) as info:
        await gateway.translate(_request(text))
    assert (info.value.code, info.value.retryable) == (code, False)
    assert engine.calls == []


async def test_same_language_is_passed_through() -> None:
    engine = MockProvider()
    result = await TranslationGateway([engine]).translate(_request(source_lang="de"))
    assert result.provider == PASSTHROUGH
    assert result.text == "hello"
    assert result.cost_usd == 0
    assert engine.calls == []


async def test_third_party_engines_need_consent() -> None:
    external = MockProvider("cloud", self_hosted=False)
    gateway = TranslationGateway([external])
    with pytest.raises(TranslationFailedError) as info:
        await gateway.translate(_request())
    assert (info.value.code, info.value.retryable) == ("no_allowed_provider", False)
    assert external.calls == []
    result = await gateway.translate(_request(allow_third_party=True))
    assert result.provider == "cloud"


async def test_third_party_engine_is_skipped_but_local_one_used() -> None:
    external = MockProvider("cloud", self_hosted=False)
    local = MockProvider("local")
    result = await TranslationGateway([external, local]).translate(_request())
    assert result.provider == "local"
    assert external.calls == []


async def test_engine_over_budget_is_skipped() -> None:
    pricey = MockProvider("pricey", price=EXPENSIVE)
    free = MockProvider("free")
    gateway = TranslationGateway([pricey, free])
    result = await gateway.translate(_request(budget_usd=Decimal(1)))
    assert result.provider == "free"
    assert result.failures == ("pricey:budget",)
    assert pricey.calls == []


async def test_budget_exceeded_when_no_engine_fits() -> None:
    gateway = TranslationGateway([MockProvider(price=EXPENSIVE)])
    with pytest.raises(TranslationFailedError) as info:
        await gateway.translate(_request(budget_usd=Decimal(1)))
    assert (info.value.code, info.value.retryable) == ("budget_exceeded", False)


async def test_cost_comes_from_billed_units() -> None:
    gateway = TranslationGateway([MockProvider(price=Price(CostUnit.CHAR, Decimal(20)))])
    result = await gateway.translate(_request("x" * 500))
    assert result.cost_usd == Decimal("0.01")
    assert gateway.estimate_cost("x" * 500, allow_third_party=False) == Decimal("0.01")


def test_estimate_is_zero_without_an_eligible_engine() -> None:
    gateway = TranslationGateway([MockProvider(self_hosted=False, price=EXPENSIVE)])
    assert gateway.estimate_cost("hello", allow_third_party=False) == 0


async def test_slow_engine_times_out_as_retryable() -> None:
    gateway = TranslationGateway([MockProvider(delay_s=1.0)], config=GatewayConfig(timeout_s=0.01))
    with pytest.raises(TranslationFailedError) as info:
        await gateway.translate(_request())
    assert info.value.retryable is True
    assert info.value.failures == ("mock:timeout",)


async def test_links_are_protected_from_the_engine() -> None:
    engine = MockProvider()
    result = await TranslationGateway([engine]).translate(
        _request("visit https://example.com/x today")
    )
    assert "https://" not in engine.calls[0].text
    assert result.text == "[de] visit https://example.com/x today"


async def test_long_text_is_split_for_the_engine() -> None:
    engine = MockProvider(max_chars=10)
    result = await TranslationGateway([engine]).translate(_request("aaaa bbbb cccc dddd"))
    assert [call.text for call in engine.calls] == ["aaaa bbbb", "cccc dddd"]
    assert result.text == "[de] aaaa bbbb [de] cccc dddd"
    assert result.input_units == 18


def test_gateway_validates_its_engines_and_config() -> None:
    with pytest.raises(ValueError, match="at least one"):
        TranslationGateway([])
    with pytest.raises(ValueError, match="unique"):
        TranslationGateway([MockProvider("a"), MockProvider("a")])
    with pytest.raises(ValueError, match="invalid"):
        GatewayConfig(timeout_s=0)


async def test_aclose_closes_every_engine() -> None:
    engines = [MockProvider("a"), MockProvider("b")]
    await TranslationGateway(engines).aclose()
    assert all(engine.closed for engine in engines)
