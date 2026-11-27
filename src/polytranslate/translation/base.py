"""Provider-agnostic translation contract (SRS section 10, FR-033..FR-035, ADR-0012).

Every engine is wrapped in an adapter that satisfies :class:`Provider`. The gateway only sees
this contract, so engines can be added, removed or reordered without touching the pipeline.

Prices are configuration, never constants in code: the operator copies them from the
provider's official price page (Phase 0 report, section 9). The default price is zero.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, Protocol

from polytranslate.core.errors import PolyTranslateError

_MILLION: Final = Decimal(1_000_000)
_CODE_MAX: Final = 64


class CostUnit(enum.StrEnum):
    CHAR = "char"  # machine-translation APIs bill input characters
    TOKEN = "token"  # noqa: S105 - a billing unit, not a credential; LLM APIs bill tokens


@dataclass(frozen=True, slots=True)
class Price:
    """USD per one million units."""

    unit: CostUnit = CostUnit.CHAR
    usd_per_m_input: Decimal = Decimal(0)
    usd_per_m_output: Decimal = Decimal(0)

    def __post_init__(self) -> None:
        if self.usd_per_m_input < 0 or self.usd_per_m_output < 0:
            raise ValueError("prices must be >= 0")

    def cost(self, input_units: int, output_units: int) -> Decimal:
        if input_units < 0 or output_units < 0:
            raise ValueError("units must be >= 0")
        total = input_units * self.usd_per_m_input + output_units * self.usd_per_m_output
        return total / _MILLION


@dataclass(frozen=True, slots=True)
class TranslationRequest:
    text: str
    target_lang: str
    source_lang: str | None = None  # None: the engine detects it


@dataclass(frozen=True, slots=True)
class ProviderOutput:
    text: str
    detected_source_lang: str | None = None
    # Billed units as reported by the provider; None when it does not report them.
    input_units: int | None = None
    output_units: int | None = None


class ProviderError(PolyTranslateError):
    """A provider call failed. ``code`` is machine-readable and never contains message text."""

    def __init__(self, code: str, *, retryable: bool) -> None:
        super().__init__(code)
        self.code = code[:_CODE_MAX]
        self.retryable = retryable


class Provider(Protocol):
    """One translation engine (adapter pattern, SRS appendix A)."""

    @property
    def name(self) -> str: ...

    @property
    def model(self) -> str: ...

    @property
    def self_hosted(self) -> bool:
        """True when text never leaves infrastructure we control (C-9)."""

    @property
    def price(self) -> Price: ...

    @property
    def max_chars(self) -> int: ...

    async def translate(self, request: TranslationRequest) -> ProviderOutput:
        """Translate or raise :class:`ProviderError`."""

    async def aclose(self) -> None: ...
