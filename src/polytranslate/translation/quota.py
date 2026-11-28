"""Daily and monthly usage limits (DEC-05, P0-03, FR-043).

Two kinds of limit apply at the same time, per day and per month (UTC):

* the number of translations - every target language counts separately (DEC-03);
* the estimated cost in USD.

Whichever is reached first blocks the next translation. A cache hit costs nothing but still
counts as a translation. Above ``warn_ratio`` of any limit the result is ``WARN`` so the user
can be told before the limit is reached (the bot message itself arrives in Phase 7).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Final

_ZERO: Final = Decimal(0)
# A reservation older than this belongs to a worker that died mid-call; it no longer counts.
# Far longer than any engine timeout, so a live call is never undercounted.
RESERVATION_TTL: Final = timedelta(minutes=15)


@dataclass(frozen=True, slots=True)
class QuotaLimits:
    """``None`` means: no limit of this kind (for overrides: keep the default)."""

    daily_count: int | None = None
    monthly_count: int | None = None
    daily_usd: Decimal | None = None
    monthly_usd: Decimal | None = None

    def __post_init__(self) -> None:
        for item in fields(self):
            value = getattr(self, item.name)
            if value is not None and value < 0:
                raise ValueError(f"{item.name} must be >= 0")

    def overridden_by(self, override: QuotaLimits) -> QuotaLimits:
        """Field-wise: a value set in ``override`` replaces the default."""
        changes = {
            item.name: getattr(override, item.name)
            for item in fields(override)
            if getattr(override, item.name) is not None
        }
        return replace(self, **changes)


@dataclass(frozen=True, slots=True)
class UsageTotals:
    day_count: int = 0
    month_count: int = 0
    day_usd: Decimal = _ZERO
    month_usd: Decimal = _ZERO

    def plus(self, cost_usd: Decimal) -> UsageTotals:
        return UsageTotals(
            day_count=self.day_count + 1,
            month_count=self.month_count + 1,
            day_usd=self.day_usd + cost_usd,
            month_usd=self.month_usd + cost_usd,
        )


class QuotaState(enum.StrEnum):
    OK = "ok"
    WARN = "warn"
    BLOCKED = "blocked"


@dataclass(frozen=True, slots=True)
class QuotaCheck:
    state: QuotaState
    limit: str | None = None  # which limit blocked or warned, e.g. "daily_count"


def check_quota(
    limits: QuotaLimits, used: UsageTotals, *, cost_usd: Decimal, warn_ratio: Decimal
) -> QuotaCheck:
    """May one more translation with this (estimated) cost run?"""
    candidates: tuple[tuple[str, Decimal, Decimal | int | None], ...] = (
        ("daily_count", Decimal(used.day_count + 1), limits.daily_count),
        ("monthly_count", Decimal(used.month_count + 1), limits.monthly_count),
        ("daily_usd", used.day_usd + cost_usd, limits.daily_usd),
        ("monthly_usd", used.month_usd + cost_usd, limits.monthly_usd),
    )
    warned: str | None = None
    for name, after, limit in candidates:
        if limit is None:
            continue
        if after > limit:
            return QuotaCheck(QuotaState.BLOCKED, name)
        if warned is None and limit > 0 and after >= Decimal(limit) * warn_ratio:
            warned = name
    if warned is not None:
        return QuotaCheck(QuotaState.WARN, warned)
    return QuotaCheck(QuotaState.OK)


@dataclass(frozen=True, slots=True)
class GlobalLimits:
    """Hard ceiling across every user combined (Phase 9, S-11: economic DoS).

    Independent of each user's own daily/monthly limit; catches many users who each stay
    under their own cap but together still overspend. ``None``: no global cap of that kind.
    """

    daily_usd: Decimal | None = None
    monthly_usd: Decimal | None = None

    def __post_init__(self) -> None:
        for value in (self.daily_usd, self.monthly_usd):
            if value is not None and value < 0:
                raise ValueError("global limits must be >= 0")

    @property
    def active(self) -> bool:
        return self.daily_usd is not None or self.monthly_usd is not None


@dataclass(frozen=True, slots=True)
class QuotaReservation:
    """Outcome of reserving one translation (Phase 9, S-11).

    ``budget_usd`` is what the engine call may spend at most: the budget left before this
    reservation, so the gateway can still pick a cheaper engine when the estimate is close.
    """

    check: QuotaCheck
    budget_usd: Decimal | None = None


def decide_reservation(
    limits: QuotaLimits,
    used: UsageTotals,
    *,
    cost_usd: Decimal,
    warn_ratio: Decimal,
    kill_switch: bool = False,
    global_limits: GlobalLimits | None = None,
    global_used: UsageTotals | None = None,
) -> QuotaReservation:
    """``used`` must already contain every open reservation of the user.

    ``kill_switch`` blocks unconditionally (S-11: an operator-flipped stop, no DB needed to
    decide). When ``global_limits`` is active, ``global_used`` must hold the same real-plus-
    reserved totals across every user; a global limit blocks before the per-user one is even
    checked, so its reason is reported as ``global_<limit>``.
    """
    if kill_switch:
        return QuotaReservation(QuotaCheck(QuotaState.BLOCKED, "kill_switch"))
    if global_limits is not None and global_limits.active and global_used is not None:
        global_check = check_quota(
            QuotaLimits(daily_usd=global_limits.daily_usd, monthly_usd=global_limits.monthly_usd),
            global_used,
            cost_usd=cost_usd,
            warn_ratio=warn_ratio,
        )
        if global_check.state is QuotaState.BLOCKED:
            return QuotaReservation(QuotaCheck(QuotaState.BLOCKED, f"global_{global_check.limit}"))
    check = check_quota(limits, used, cost_usd=cost_usd, warn_ratio=warn_ratio)
    if check.state is QuotaState.BLOCKED:
        return QuotaReservation(check)
    return QuotaReservation(check, remaining_usd(limits, used))


def remaining_usd(limits: QuotaLimits, used: UsageTotals) -> Decimal | None:
    """Budget left today and this month, whichever is smaller; None when unlimited."""
    left = [
        limit - spent
        for limit, spent in ((limits.daily_usd, used.day_usd), (limits.monthly_usd, used.month_usd))
        if limit is not None
    ]
    return max(_ZERO, min(left)) if left else None


def period_starts(now: datetime) -> tuple[datetime, datetime]:
    """Start of the current UTC day and month."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    day = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return day, day.replace(day=1)
