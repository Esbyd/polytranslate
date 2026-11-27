"""Live check of the LibreTranslate engine against a real, self-hosted server (ADR-0012).

Skipped unless ``PT_LIBRETRANSLATE_URL`` points at a running server with the en, de and fa
models loaded, e.g.::

    export PT_LIBRETRANSLATE_URL=http://127.0.0.1:5000
    uv run pytest tests/integration/test_libretranslate_live.py

Only made-up sample sentences are sent; no user data is involved.
"""

from __future__ import annotations

import os
from decimal import Decimal

import pytest

from polytranslate.translation.base import CostUnit, Price, ProviderError, TranslationRequest
from polytranslate.translation.cache import MemoryCache
from polytranslate.translation.gateway import GatewayRequest, TranslationGateway
from polytranslate.translation.providers import LibreTranslateProvider

URL = os.environ.get("PT_LIBRETRANSLATE_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="PT_LIBRETRANSLATE_URL is not set")

SAMPLE = "Good morning. The weather is very nice today."
FA_SAMPLE = "سلام، امروز هوا خیلی خوب است."


def _has_persian(text: str) -> bool:
    return any("؀" <= ch <= "ۿ" for ch in text)


def _provider(**kwargs: object) -> LibreTranslateProvider:
    return LibreTranslateProvider(URL, timeout_s=120.0, **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize("target", ["de", "fa"])
async def test_translates_with_auto_detection(target: str) -> None:
    provider = _provider()
    try:
        out = await provider.translate(TranslationRequest(SAMPLE, target))
    finally:
        await provider.aclose()
    assert out.text.strip()
    assert out.text != SAMPLE
    assert out.detected_source_lang == "en"
    assert out.input_units == len(SAMPLE)


@pytest.mark.parametrize("target", ["en", "de"])
async def test_translates_from_persian_with_auto_detection(target: str) -> None:
    provider = _provider()
    try:
        out = await provider.translate(TranslationRequest(FA_SAMPLE, target))
    finally:
        await provider.aclose()
    assert out.text.strip()
    assert out.detected_source_lang == "fa"
    assert out.input_units == len(FA_SAMPLE)
    assert not _has_persian(out.text)


@pytest.mark.parametrize("target", ["en", "de"])
async def test_translates_from_explicit_persian_source(target: str) -> None:
    provider = _provider()
    try:
        out = await provider.translate(TranslationRequest(FA_SAMPLE, target, source_lang="fa"))
    finally:
        await provider.aclose()
    assert out.text.strip()
    assert not _has_persian(out.text)


async def test_gateway_keeps_links_and_mentions_in_persian_text() -> None:
    text = "راهنما را در https://example.com/docs/start بخوانید و از @support_team کمک بخواهید."
    gateway = TranslationGateway([_provider()], cache=MemoryCache())
    request = GatewayRequest(text=text, target_lang="en", cache_scope="user:1", source_lang="fa")
    try:
        result = await gateway.translate(request)
    finally:
        await gateway.aclose()
    assert "https://example.com/docs/start" in result.text
    assert "@support_team" in result.text
    assert "[[" not in result.text
    assert not _has_persian(result.text)


async def test_explicit_source_and_regional_target_tag() -> None:
    provider = _provider()
    try:
        out = await provider.translate(TranslationRequest(SAMPLE, "de-DE", source_lang="en"))
    finally:
        await provider.aclose()
    assert out.text.strip()
    assert out.text != SAMPLE


async def test_unloaded_language_is_a_permanent_error() -> None:
    provider = _provider()
    try:
        with pytest.raises(ProviderError) as info:
            await provider.translate(TranslationRequest(SAMPLE, "ja", source_lang="en"))
    finally:
        await provider.aclose()
    assert info.value.code == "http_400"
    assert info.value.retryable is False


async def test_unreachable_server_is_retryable() -> None:
    provider = LibreTranslateProvider("http://127.0.0.1:9", timeout_s=5.0)
    try:
        with pytest.raises(ProviderError) as info:
            await provider.translate(TranslationRequest(SAMPLE, "de"))
    finally:
        await provider.aclose()
    assert info.value.retryable is True


async def test_gateway_keeps_links_and_mentions_and_uses_the_cache() -> None:
    text = "Read the guide at https://example.com/docs/start and ask @support_team for help."
    engine = _provider(price=Price(CostUnit.CHAR, Decimal(20)))
    gateway = TranslationGateway([engine], cache=MemoryCache())
    request = GatewayRequest(text=text, target_lang="de", cache_scope="user:1", source_lang="en")
    try:
        first = await gateway.translate(request)
        second = await gateway.translate(request)
    finally:
        await gateway.aclose()
    # The engine may move or drop placeholders; restore() guarantees nothing is lost.
    assert "https://example.com/docs/start" in first.text
    assert "@support_team" in first.text
    assert "[[" not in first.text
    assert first.provider == "libretranslate"
    assert first.cached is False
    # Billed units are the characters actually sent: links travel as short placeholders.
    assert 0 < first.input_units < len(text)
    assert first.cost_usd == Price(CostUnit.CHAR, Decimal(20)).cost(first.input_units, 0)
    assert second.cached is True
    assert second.text == first.text
    assert second.cost_usd == 0


async def test_gateway_splits_long_text_for_the_engine() -> None:
    paragraph = "This is a sentence about translation quality. " * 6
    text = "\n\n".join([paragraph.strip()] * 3)
    engine = LibreTranslateProvider(URL, timeout_s=120.0, max_chars=400)
    gateway = TranslationGateway([engine])
    try:
        result = await gateway.translate(
            GatewayRequest(text=text, target_lang="fa", cache_scope="user:1", source_lang="en")
        )
    finally:
        await gateway.aclose()
    assert result.text.count("\n\n") == 2  # paragraph breaks survive the split
    assert result.input_units == len(text.replace("\n\n", ""))
