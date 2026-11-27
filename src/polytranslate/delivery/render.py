"""Text of a delivered translation (FR-037, DEC-01, P0-02, P0-08).

Every part carries a language label (P0-02: all languages share one topic). A correction for an
edited source message is marked (DEC-01). The last part links to the source message, or names
the source when no link exists. Messages are sent as plain text, so nothing in the translated
text is ever interpreted as markup.

Telegram limits a message to 4096 UTF-16 code units; long translations are split on paragraph
and sentence boundaries (:func:`polytranslate.translation.text.split_text`).
"""

from __future__ import annotations

from dataclasses import dataclass
from string import Formatter
from typing import Final

from polytranslate.db.models import ChatKind
from polytranslate.translation.text import split_text

TEXT_LIMIT: Final = 4096  # UTF-16 code units
CAPTION_LIMIT: Final = 1024  # media captions (Phase 8)
TOPIC_NAME_LIMIT: Final = 128
CORRECTION_MARK: Final = "✏️ correction"
PROTECTED_NOTE: Final = "\U0001f512 protected source: media is not reposted"
TOO_LARGE_NOTE: Final = "\U0001f4ce media too large to repost"
UNAVAILABLE_NOTE: Final = "\U0001f4ce media could not be reposted"
TOPIC_FIELDS: Final = frozenset({"title", "username"})
_MIN_BODY: Final = 200
_SHRINK: Final = 0.9
_CHANNEL_OFFSET: Final = 10**12  # marked id = -(10**12 + id): supergroups and channels


@dataclass(frozen=True, slots=True)
class SourceInfo:
    tg_chat_id: int
    kind: ChatKind
    title: str | None
    username: str | None
    is_protected: bool


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _clip(text: str, limit: int) -> str:
    if utf16_len(text) <= limit:
        return text
    out = text
    while utf16_len(out) > limit - 1:
        out = out[:-1]
    return out.rstrip() + "…"


def validate_topic_template(template: str) -> None:
    """Raises ValueError unless ``template`` uses only ``{title}`` and ``{username}``."""
    try:
        fields = {name for _, name, _, _ in Formatter().parse(template) if name is not None}
    except ValueError as exc:
        raise ValueError(f"invalid topic name template: {exc}") from None
    unknown = fields - TOPIC_FIELDS
    if unknown or "" in fields:
        raise ValueError("topic name template may only use {title} and {username}")


def display_name(source: SourceInfo) -> str:
    title = (source.title or "").strip()
    if title:
        return title
    if source.username:
        return f"@{source.username}"
    return f"Source {source.tg_chat_id}"


def topic_name(source: SourceInfo, template: str = "{title}") -> str:
    """FR-021: the topic is named after its source, through a configurable template."""
    title = display_name(source)
    name = template.format_map({"title": title, "username": source.username or ""}).strip()
    return _clip(" ".join((name or title).split()), TOPIC_NAME_LIMIT)


def source_link(source: SourceInfo, tg_message_id: int) -> str | None:
    if source.username:
        return f"https://t.me/{source.username}/{tg_message_id}"
    # Marked ids of channels and supergroups are -(10**12 + channel_id); the string prefix
    # "-100" is not enough, a small channel_id would keep leading zeros.
    short_id = -source.tg_chat_id - _CHANNEL_OFFSET
    if source.kind is not ChatKind.GROUP and short_id > 0:
        return f"https://t.me/c/{short_id}/{tg_message_id}"  # members-only link
    return None  # basic groups have no message links


def _footer(
    source: SourceInfo, tg_message_id: int, *, has_media: bool, media_note: str | None
) -> str:
    link = source_link(source, tg_message_id)
    lines = [f"↗ {link}" if link else f"↗ {_clip(display_name(source), 128)}"]
    if media_note:
        lines.append(media_note)  # Phase 8: why the media is missing
    elif has_media and source.is_protected:
        lines.append(PROTECTED_NOTE)  # P0-08
    return "\n".join(lines)


def source_footer(source: SourceInfo, tg_message_id: int, *, media_note: str | None) -> str:
    """Caption or text of a media-only message: the source link and, if any, the media note."""
    return _footer(source, tg_message_id, has_media=True, media_note=media_note)


def caption_label(lang: str) -> str:
    """Caption of a media message whose translation follows as separate text messages."""
    return f"[{lang}]"


def _header(lang: str, number: int, total: int, *, is_correction: bool) -> str:
    header = f"[{lang}]"
    if is_correction and number == 1:
        header += f" {CORRECTION_MARK}"
    if total > 1:
        header += f" ({number}/{total})"
    return header


def render_parts(
    text: str,
    *,
    lang: str,
    source: SourceInfo,
    tg_message_id: int,
    is_correction: bool = False,
    has_media: bool = False,
    media_note: str | None = None,
    limit: int = TEXT_LIMIT,
) -> list[str]:
    """The messages to send, in order; empty when there is no text.

    ``media_note`` replaces the protected-source note: it says why media is not reposted.
    """
    body = text.strip()
    if not body:
        return []
    footer = _footer(source, tg_message_id, has_media=has_media, media_note=media_note)
    widest = _header(lang, 999, 999, is_correction=is_correction)
    budget = limit - utf16_len(widest) - 1 - utf16_len(footer) - 2
    if budget < _MIN_BODY:
        raise ValueError("message limit too small for header and footer")
    while True:
        chunks = [piece.strip() for piece, _ in split_text(body, budget)]
        chunks = [chunk for chunk in chunks if chunk]
        total = len(chunks)
        parts = [
            _header(lang, number, total, is_correction=is_correction) + "\n" + chunk
            for number, chunk in enumerate(chunks, 1)
        ]
        parts[-1] += "\n\n" + footer
        # split_text counts code points; emoji and other astral characters count twice here.
        if all(utf16_len(part) <= limit for part in parts) or budget <= _MIN_BODY:
            return parts
        budget = max(_MIN_BODY, int(budget * _SHRINK))
