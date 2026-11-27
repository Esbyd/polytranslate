"""Text handling around the engine call (FR-034, NFR-021).

* :func:`protect` swaps links, e-mail addresses and @mentions for numbered placeholders before
  the text goes to an engine, so the engine cannot translate or break them; :func:`restore`
  puts them back. A placeholder the engine dropped is appended at the end: a link is never lost.
* :func:`split_text` cuts long text into pieces an engine accepts, preferring paragraph, line,
  sentence and word boundaries. The whitespace between pieces is kept aside and restored as is.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

_PLACEHOLDER_RE: Final = re.compile(r"\[\[\s*(\d+)\s*\]\]")
_PROTECTED_RE: Final = re.compile(
    r"(?:https?://|tg://|www\.)[^\s<>\"']+"  # links
    r"|[\w.+-]+@[\w-]+(?:\.[\w-]+)+"  # e-mail addresses
    r"|(?<![\w@])@[A-Za-z][A-Za-z0-9_]{3,31}"  # Telegram @usernames
)
# Punctuation that usually ends the sentence, not the link.
_TRAILING: Final = ".,;:!?)]}»\"'"
# Boundaries tried from best to worst; the int is how many characters stay in the left piece.
_BOUNDARIES: Final = (
    ("\n\n", 0),
    ("\n", 0),
    (". ", 1),
    ("! ", 1),
    ("? ", 1),
    ("؟ ", 1),
    ("。", 1),
    (" ", 0),
)


@dataclass(frozen=True, slots=True)
class Protected:
    text: str
    items: tuple[str, ...] = ()


def protect(text: str) -> Protected:
    """Replace protected spans with ``[[n]]`` (1-based)."""
    if _PLACEHOLDER_RE.search(text):
        # The text already looks like our placeholders; masking could not be undone safely.
        return Protected(text)
    items: list[str] = []

    def mask(match: re.Match[str]) -> str:
        value = match.group(0)
        kept = value.rstrip(_TRAILING)
        if not kept:
            return value
        items.append(kept)
        return f"[[{len(items)}]]{value[len(kept) :]}"

    return Protected(_PROTECTED_RE.sub(mask, text), tuple(items))


def restore(translated: str, items: tuple[str, ...]) -> str:
    if not items:
        return translated
    seen: set[int] = set()

    def unmask(match: re.Match[str]) -> str:
        index = int(match.group(1))
        if 1 <= index <= len(items):
            seen.add(index)
            return items[index - 1]
        return match.group(0)

    result = _PLACEHOLDER_RE.sub(unmask, translated)
    missing = [item for number, item in enumerate(items, start=1) if number not in seen]
    if missing:
        result = result.rstrip() + "\n" + "\n".join(missing)
    return result


def split_text(text: str, limit: int) -> list[tuple[str, str]]:
    """``(piece, whitespace_after)`` pairs; no piece is longer than ``limit``.

    ``"".join(piece + sep for piece, sep in split_text(t, n)) == t`` always holds.
    """
    if limit < 1:
        raise ValueError("limit must be >= 1")
    pieces: list[tuple[str, str]] = []
    rest = text
    while len(rest) > limit:
        cut = _cut_point(rest, limit)
        after = rest[cut:]
        body = after.lstrip()
        pieces.append((rest[:cut], after[: len(after) - len(body)]))
        rest = body
    pieces.append((rest, ""))
    return pieces


def _cut_point(text: str, limit: int) -> int:
    for boundary, keep in _BOUNDARIES:
        index = text.rfind(boundary, 1, limit + len(boundary))
        cut = index + keep
        if index > 0 and 0 < cut <= limit:
            return cut
    return limit  # no boundary at all: hard cut
