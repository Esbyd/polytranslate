"""Outbox job kinds, their queues and deduplication keys (ADR-0003, NFR-009).

The Taskiq message carries only the outbox row id; workers read everything else from PostgreSQL.
Each worker service listens on its own Redis queue, so a translator never receives a delivery
job and the other way round.
"""

from __future__ import annotations

from typing import Final

TRANSLATE_MESSAGE: Final = "translate.message"
TRANSLATE_EDIT: Final = "translate.edit"  # DEC-01: correction for an edited source message
DELIVER_TRANSLATION: Final = "deliver.translation"  # Phase 6: one finished translation

TRANSLATION: Final = frozenset({TRANSLATE_MESSAGE, TRANSLATE_EDIT})
DELIVERY: Final = frozenset({DELIVER_TRANSLATION})
ALL: Final = TRANSLATION | DELIVERY

QUEUE_TRANSLATION: Final = "polytranslate"  # the Phase 5 queue name, kept unchanged
QUEUE_DELIVERY: Final = "polytranslate.delivery"


def queue_for(kind: str) -> str:
    if kind in TRANSLATION:
        return QUEUE_TRANSLATION
    if kind in DELIVERY:
        return QUEUE_DELIVERY
    raise ValueError(f"unknown job kind: {kind}")


def dedup_key(kind: str, row_id: int) -> str:
    """One job per row: a stored message version (``translate.*``) or a finished translation
    (``deliver.*``). Both ids are unique, so a repeated event never queues a second job."""
    if kind not in ALL:
        raise ValueError(f"unknown job kind: {kind}")
    return f"{kind}:{row_id}"
