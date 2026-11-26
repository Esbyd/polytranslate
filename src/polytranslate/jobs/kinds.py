"""Outbox job kinds and their deduplication keys (ADR-0003, NFR-009).

Workers for these kinds arrive with the translation gateway (Phase 5) and delivery (Phase 6).
The Taskiq message carries only the outbox row id; workers read everything else from PostgreSQL.
"""

from __future__ import annotations

from typing import Final

TRANSLATE_MESSAGE: Final = "translate.message"
TRANSLATE_EDIT: Final = "translate.edit"  # DEC-01: correction for an edited source message

ALL: Final = frozenset({TRANSLATE_MESSAGE, TRANSLATE_EDIT})


def dedup_key(kind: str, message_row_id: int) -> str:
    """One job per stored message version: the row id is unique for each version."""
    if kind not in ALL:
        raise ValueError(f"unknown job kind: {kind}")
    return f"{kind}:{message_row_id}"
