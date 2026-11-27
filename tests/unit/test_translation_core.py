"""Phase 5 building blocks: text protection/splitting, cache scope/keys, quota rules."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from polytranslate.translation.base import CostUnit, Price
from polytranslate.translation.cache import (
    SHARED_SCOPE,
    CachedTranslation,
    MemoryCache,
    cache_key,
    choose_scope,
    user_scope,
)
from polytranslate.translation.quota import (
    QuotaLimits,
    QuotaState,
    UsageTotals,
    check_quota,
    period_starts,
    remaining_usd,
)
from polytranslate.translation.text import protect, restore, split_text

WARN = Decimal("0.8")


# ---------------------------------------------------------------- text (FR-034)
def test_protect_masks_links_emails_and_mentions() -> None:
    text = "see https://example.com/a?b=1, mail me@example.org or ping @someone_here."
    protected = protect(text)
    assert "https://" not in protected.text
    assert "me@example.org" not in protected.text
    assert "@someone_here" not in protected.text
    assert protected.items == ("https://example.com/a?b=1", "me@example.org", "@someone_here")
    # trailing punctuation stays in the sentence, not in the link
    assert protected.text.startswith("see [[1]], mail [[2]]")
    assert restore(protected.text, protected.items) == text


def test_restore_appends_dropped_placeholders() -> None:
    protected = protect("read https://example.com now")
    restored = restore("lies jetzt", protected.items)
    assert restored == "lies jetzt\nhttps://example.com"


def test_restore_tolerates_engine_spacing() -> None:
    protected = protect("go to https://example.com")
    assert restore("geh zu [[ 1 ]]", protected.items) == "geh zu https://example.com"


def test_protect_leaves_text_with_existing_placeholders_alone() -> None:
    text = "literal [[1]] and https://example.com"
    protected = protect(text)
    assert protected.text == text
    assert protected.items == ()


def test_plain_text_is_not_masked() -> None:
    protected = protect("hello world, no links here")
    assert protected.items == ()
    assert restore(protected.text, protected.items) == "hello world, no links here"


@pytest.mark.parametrize("limit", [1, 5, 12, 40, 1000])
def test_split_text_round_trips_and_respects_limit(limit: int) -> None:
    text = "First sentence here. Second one!\n\nNew paragraph with several words\nend"
    pieces = split_text(text, limit)
    assert "".join(piece + sep for piece, sep in pieces) == text
    assert all(len(piece) <= limit for piece, _ in pieces)


def test_split_text_prefers_paragraph_boundary() -> None:
    pieces = split_text("aaaa bbbb\n\ncccc", 12)
    assert pieces == [("aaaa bbbb", "\n\n"), ("cccc", "")]


def test_split_text_rejects_bad_limit() -> None:
    with pytest.raises(ValueError, match="limit"):
        split_text("abc", 0)


# ---------------------------------------------------------------- cache (P0-07)
def test_shared_scope_only_for_public_unprotected_with_both_switches() -> None:
    base: dict[str, Any] = {
        "user_id": 7,
        "is_public": True,
        "is_protected": False,
        "admin_allows_shared": True,
        "user_allows_shared": True,
    }
    assert choose_scope(**base) == SHARED_SCOPE
    for flag, value in (
        ("is_public", False),
        ("is_protected", True),
        ("admin_allows_shared", False),
        ("user_allows_shared", False),
    ):
        assert choose_scope(**{**base, flag: value}) == user_scope(7)


@pytest.mark.parametrize("bad", [0, -1, True])
def test_user_scope_rejects_bad_ids(bad: int) -> None:
    with pytest.raises(ValueError, match="user_id"):
        user_scope(bad)


def _key(**overrides: str | None) -> str:
    values: dict[str, str | None] = {
        "scope": "user:1",
        "text": "hello",
        "source_lang": "en",
        "target_lang": "de",
        "provider": "mock",
        "model": "echo",
        "variant": "standard",
    }
    values.update(overrides)
    return cache_key(**values)  # type: ignore[arg-type]


def test_cache_key_changes_with_every_part_and_hides_text() -> None:
    base = _key()
    assert "hello" not in base
    assert base.startswith("pt:tr:user:1:")
    for name, value in (
        ("scope", "user:2"),
        ("text", "hello!"),
        ("source_lang", None),
        ("target_lang", "fr"),
        ("provider", "libretranslate"),
        ("model", "other"),
        ("variant", "formal"),
    ):
        assert _key(**{name: value}) != base, name
    assert _key() == base


def test_cache_key_parts_are_separated() -> None:
    assert _key(provider="ab", model="c") != _key(provider="a", model="bc")


def test_cached_translation_round_trip_and_bad_payloads() -> None:
    value = CachedTranslation("سلام", "en")
    assert CachedTranslation.loads(value.dumps()) == value
    assert CachedTranslation.loads(value.dumps().encode()) == value
    for raw in ("not json", "[]", '{"t": 1}', "{}"):
        assert CachedTranslation.loads(raw) is None
    assert CachedTranslation.loads('{"t": "x", "d": 5}') == CachedTranslation("x", None)


async def test_memory_cache_get_set() -> None:
    cache = MemoryCache()
    assert await cache.get("k") is None
    await cache.set("k", CachedTranslation("v"), 60)
    assert await cache.get("k") == CachedTranslation("v")
    assert len(cache) == 1


# ---------------------------------------------------------------- quota (DEC-05)
def test_no_limits_is_ok() -> None:
    check = check_quota(QuotaLimits(), UsageTotals(), cost_usd=Decimal(5), warn_ratio=WARN)
    assert check.state is QuotaState.OK
    assert remaining_usd(QuotaLimits(), UsageTotals()) is None


def test_count_limit_blocks_the_next_translation() -> None:
    limits = QuotaLimits(daily_count=2)
    used = UsageTotals(day_count=2, month_count=2)
    check = check_quota(limits, used, cost_usd=Decimal(0), warn_ratio=WARN)
    assert check.state is QuotaState.BLOCKED
    assert check.limit == "daily_count"


def test_usd_limit_blocks_by_estimated_cost() -> None:
    limits = QuotaLimits(monthly_usd=Decimal("1.00"))
    used = UsageTotals(month_usd=Decimal("0.95"))
    blocked = check_quota(limits, used, cost_usd=Decimal("0.10"), warn_ratio=WARN)
    assert (blocked.state, blocked.limit) == (QuotaState.BLOCKED, "monthly_usd")
    near = check_quota(limits, used, cost_usd=Decimal("0.05"), warn_ratio=WARN)
    assert (near.state, near.limit) == (QuotaState.WARN, "monthly_usd")


def test_warns_near_a_limit() -> None:
    check = check_quota(
        QuotaLimits(daily_count=10), UsageTotals(day_count=7), cost_usd=Decimal(0), warn_ratio=WARN
    )
    assert (check.state, check.limit) == (QuotaState.WARN, "daily_count")


def test_zero_limit_blocks_everything() -> None:
    check = check_quota(
        QuotaLimits(daily_count=0), UsageTotals(), cost_usd=Decimal(0), warn_ratio=WARN
    )
    assert check.state is QuotaState.BLOCKED


def test_override_replaces_only_set_fields() -> None:
    defaults = QuotaLimits(daily_count=100, monthly_usd=Decimal(5))
    merged = defaults.overridden_by(QuotaLimits(daily_count=3))
    assert merged == QuotaLimits(daily_count=3, monthly_usd=Decimal(5))


def test_negative_limits_are_refused() -> None:
    with pytest.raises(ValueError, match="daily_usd"):
        QuotaLimits(daily_usd=Decimal(-1))


def test_remaining_usd_is_the_smaller_budget_and_never_negative() -> None:
    limits = QuotaLimits(daily_usd=Decimal(1), monthly_usd=Decimal(3))
    used = UsageTotals(day_usd=Decimal("0.25"), month_usd=Decimal("2.90"))
    assert remaining_usd(limits, used) == Decimal("0.10")
    over = UsageTotals(day_usd=Decimal(2), month_usd=Decimal(2))
    assert remaining_usd(limits, over) == Decimal(0)


def test_usage_plus_counts_one_translation() -> None:
    assert UsageTotals().plus(Decimal("0.5")) == UsageTotals(1, 1, Decimal("0.5"), Decimal("0.5"))


def test_period_starts_are_utc() -> None:
    tehran = timezone(timedelta(hours=3, minutes=30))
    day, month = period_starts(datetime(2026, 12, 1, 2, 0, tzinfo=tehran))  # 30 Nov UTC
    assert day == datetime(2026, 11, 30, tzinfo=UTC)
    assert month == datetime(2026, 11, 1, tzinfo=UTC)
    with pytest.raises(ValueError, match="timezone"):
        period_starts(datetime(2026, 1, 1))  # noqa: DTZ001


# ---------------------------------------------------------------- price
def test_price_per_million_units() -> None:
    price = Price(CostUnit.CHAR, Decimal(20))
    assert price.cost(1_000_000, 0) == Decimal(20)
    assert price.cost(500, 0) == Decimal("0.01")
    with pytest.raises(ValueError, match="units"):
        price.cost(-1, 0)
    with pytest.raises(ValueError, match="prices"):
        Price(CostUnit.CHAR, Decimal(-1))
