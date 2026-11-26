"""Exponential backoff with jitter (NFR-010), shared by the outbox relay and the listener."""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

_RNG: Final = random.SystemRandom()
_MAX_EXPONENT: Final = 64  # keeps factor ** n finite for absurd attempt numbers


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    base_s: float = 2.0
    factor: float = 2.0
    max_s: float = 600.0
    jitter: float = 0.2  # +/- 20 %

    def __post_init__(self) -> None:
        if self.base_s <= 0 or self.max_s < self.base_s:
            raise ValueError("need 0 < base_s <= max_s")
        if self.factor < 1:
            raise ValueError("factor must be >= 1")
        if not 0 <= self.jitter < 1:
            raise ValueError("jitter must be in [0, 1)")

    def delay(self, attempt: int, *, rand: Callable[[], float] | None = None) -> float:
        """Seconds to wait before retry number ``attempt`` (1-based)."""
        if attempt < 1:
            raise ValueError("attempt starts at 1")
        exponent = min(attempt - 1, _MAX_EXPONENT)
        raw = min(self.max_s, self.base_s * self.factor**exponent)
        sample = (rand or _RNG.random)()
        return max(0.0, raw * (1 - self.jitter + 2 * self.jitter * sample))
