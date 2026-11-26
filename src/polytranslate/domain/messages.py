"""Message rules that do not depend on Telegram or the database (FR-023, FR-026, DEC-01).

* :func:`text_hash` fingerprints the *normalised* text. Channels emit many edit events that do not
  change the text (reactions, view counters, link previews); only a changed hash is a real edit.
* :func:`filter_reason` decides whether a message enters the pipeline. A filtered message keeps a
  machine-readable reason; its content is never logged.
"""

from __future__ import annotations

import enum
import hashlib
import unicodedata
from collections.abc import Mapping
from typing import Final

TEXT_HASH_BYTES: Final = 32  # SHA-256, matches ck_messages_text_hash_length


class FilterReason(enum.StrEnum):
    EMPTY = "empty"  # no text and no media (e.g. a service message)
    FORWARD = "forward_disabled"  # the source is set to skip forwarded posts


def normalize_text(text: str | None) -> str:
    """NFC, Unix newlines, no trailing spaces per line, no surrounding blank space."""
    if not text:
        return ""
    unified = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in unified.split("\n")).strip()


def text_hash(text: str | None) -> bytes | None:
    """SHA-256 of the normalised text, or None when there is no text."""
    normalised = normalize_text(text)
    if not normalised:
        return None
    return hashlib.sha256(normalised.encode("utf-8")).digest()


def filter_reason(
    *, text: str | None, has_media: bool, is_forward: bool, settings: Mapping[str, object]
) -> FilterReason | None:
    """Why the message must not be processed, or None when it is eligible."""
    if not normalize_text(text) and not has_media:
        return FilterReason.EMPTY
    if is_forward and settings.get("skip_forwards") is True:
        return FilterReason.FORWARD
    return None
