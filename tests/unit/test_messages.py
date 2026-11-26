"""Message rules, job kinds and retry backoff (FR-023, FR-026, DEC-01, NFR-009, NFR-010)."""

from __future__ import annotations

import pytest

from polytranslate.domain.messages import (
    TEXT_HASH_BYTES,
    FilterReason,
    filter_reason,
    normalize_text,
    text_hash,
)
from polytranslate.jobs import kinds
from polytranslate.jobs.retry import RetryPolicy


# --------------------------------------------------------------------------- normalisation
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ""),
        ("", ""),
        ("  \n\t ", ""),
        ("hello", "hello"),
        ("  hello  \r\nworld \r", "hello\nworld"),
        ("line one   \nline two\t", "line one\nline two"),
        ("café", "café"),  # NFD -> NFC
    ],
)
def test_normalize_text(raw: str | None, expected: str) -> None:
    assert normalize_text(raw) == expected


def test_text_hash_ignores_cosmetic_changes() -> None:
    base = text_hash("Breaking news\nsecond line")
    assert base is not None
    assert len(base) == TEXT_HASH_BYTES
    assert text_hash("Breaking news  \r\nsecond line\n\n") == base
    assert text_hash("Breaking news\nsecond line!") != base


def test_text_hash_of_no_text_is_none() -> None:
    assert text_hash(None) is None
    assert text_hash("   ") is None


def test_text_hash_normalises_unicode() -> None:
    assert text_hash("café") == text_hash("café")


# --------------------------------------------------------------------------- filtering
def test_filter_empty_message() -> None:
    reason = filter_reason(text="  ", has_media=False, is_forward=False, settings={})
    assert reason is FilterReason.EMPTY


def test_media_without_text_is_eligible() -> None:
    assert filter_reason(text=None, has_media=True, is_forward=False, settings={}) is None


def test_forward_filtered_only_when_enabled() -> None:
    def check(settings: dict[str, object]) -> FilterReason | None:
        return filter_reason(text="hi", has_media=False, is_forward=True, settings=settings)

    assert check({}) is None
    assert check({"skip_forwards": False}) is None
    assert check({"skip_forwards": "yes"}) is None  # only a real boolean switches it on
    assert check({"skip_forwards": True}) is FilterReason.FORWARD


# --------------------------------------------------------------------------- job kinds
def test_dedup_key_per_message_version() -> None:
    assert kinds.dedup_key(kinds.TRANSLATE_MESSAGE, 42) == "translate.message:42"
    assert kinds.dedup_key(kinds.TRANSLATE_EDIT, 42) == "translate.edit:42"
    assert kinds.dedup_key(kinds.TRANSLATE_MESSAGE, 42) != kinds.dedup_key(
        kinds.TRANSLATE_MESSAGE, 43
    )


def test_dedup_key_rejects_unknown_kind() -> None:
    with pytest.raises(ValueError, match="unknown job kind"):
        kinds.dedup_key("delete.everything", 1)


# --------------------------------------------------------------------------- retry
def test_retry_grows_exponentially_up_to_max() -> None:
    policy = RetryPolicy(base_s=2.0, factor=2.0, max_s=30.0, jitter=0.0)
    assert [policy.delay(n) for n in range(1, 7)] == [2.0, 4.0, 8.0, 16.0, 30.0, 30.0]


def test_retry_jitter_stays_in_band() -> None:
    policy = RetryPolicy(base_s=10.0, max_s=10.0, jitter=0.2)
    assert policy.delay(1, rand=lambda: 0.0) == pytest.approx(8.0)
    assert policy.delay(1, rand=lambda: 1.0) == pytest.approx(12.0)
    for _ in range(200):
        assert 8.0 <= policy.delay(1) <= 12.0


def test_retry_survives_absurd_attempt_numbers() -> None:
    policy = RetryPolicy(base_s=1.0, max_s=60.0, jitter=0.0)
    assert policy.delay(10_000) == 60.0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"base_s": 0.0},
        {"base_s": 5.0, "max_s": 1.0},
        {"factor": 0.5},
        {"jitter": 1.0},
        {"jitter": -0.1},
    ],
)
def test_retry_policy_validation(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError, match=r"base_s|factor|jitter"):
        RetryPolicy(**kwargs)


def test_retry_attempt_starts_at_one() -> None:
    with pytest.raises(ValueError, match="attempt starts at 1"):
        RetryPolicy().delay(0)
