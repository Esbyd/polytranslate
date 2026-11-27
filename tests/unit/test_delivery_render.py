"""Text of a delivered translation: labels, corrections, source links and splitting."""

from __future__ import annotations

import pytest

from polytranslate.db.models import ChatKind
from polytranslate.delivery.render import (
    CORRECTION_MARK,
    PROTECTED_NOTE,
    TOPIC_NAME_LIMIT,
    SourceInfo,
    display_name,
    render_parts,
    source_link,
    topic_name,
    utf16_len,
    validate_topic_template,
)

CHANNEL = SourceInfo(-1001234567890, ChatKind.CHANNEL, "World News", None, False)
PUBLIC = SourceInfo(-1001234567890, ChatKind.CHANNEL, "World News", "worldnews", False)
GROUP = SourceInfo(-4567, ChatKind.GROUP, "Family", None, False)


# ------------------------------------------------------------------ source links
@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (PUBLIC, "https://t.me/worldnews/7"),
        (CHANNEL, "https://t.me/c/1234567890/7"),
        # A small channel id must not keep the zeros of the -100 prefix.
        (SourceInfo(-1000000000042, ChatKind.SUPERGROUP, "t", None, False), "https://t.me/c/42/7"),
        (GROUP, None),  # basic groups have no message links
        (SourceInfo(-4567, ChatKind.CHANNEL, "t", None, False), None),  # not a marked id
    ],
)
def test_source_link(source: SourceInfo, expected: str | None) -> None:
    assert source_link(source, 7) == expected


def test_display_name_falls_back_to_username_then_id() -> None:
    assert display_name(CHANNEL) == "World News"
    assert display_name(SourceInfo(-1001, ChatKind.CHANNEL, "  ", "news", False)) == "@news"
    assert display_name(SourceInfo(-1001, ChatKind.CHANNEL, None, None, False)) == "Source -1001"


# ------------------------------------------------------------------ topic names
@pytest.mark.parametrize("template", ["{title}", "{username}", "{title} (@{username})", "plain"])
def test_valid_topic_templates(template: str) -> None:
    validate_topic_template(template)


@pytest.mark.parametrize("template", ["{other}", "{}", "{0}", "{title", "{title.upper}"])
def test_invalid_topic_templates(template: str) -> None:
    with pytest.raises(ValueError, match="template"):
        validate_topic_template(template)


def test_topic_name_uses_the_template_and_collapses_whitespace() -> None:
    assert topic_name(PUBLIC, "{title}  ·\n{username}") == "World News · worldnews"


def test_empty_topic_name_falls_back_to_the_title() -> None:
    assert topic_name(CHANNEL, "{username}") == "World News"


def test_long_topic_name_is_clipped() -> None:
    source = SourceInfo(-1001, ChatKind.CHANNEL, "😀" * 200, None, False)
    name = topic_name(source)
    assert utf16_len(name) <= TOPIC_NAME_LIMIT
    assert name.endswith("…")


# ------------------------------------------------------------------ parts
def test_short_translation_is_one_labelled_part_with_a_link() -> None:
    assert render_parts(" Hallo Welt ", lang="de", source=CHANNEL, tg_message_id=7) == [
        "[de]\nHallo Welt\n\n↗ https://t.me/c/1234567890/7"
    ]


def test_source_without_link_is_named() -> None:
    (part,) = render_parts("Hallo", lang="de", source=GROUP, tg_message_id=7)
    assert part.endswith("\n\n↗ Family")


def test_correction_is_marked() -> None:
    (part,) = render_parts("Hallo", lang="de", source=CHANNEL, tg_message_id=7, is_correction=True)
    assert part.startswith(f"[de] {CORRECTION_MARK}\n")


@pytest.mark.parametrize(("has_media", "protected"), [(True, True), (True, False), (False, True)])
def test_protected_note_only_for_protected_media(has_media: bool, protected: bool) -> None:
    source = SourceInfo(-1001234567890, ChatKind.CHANNEL, "t", None, protected)
    (part,) = render_parts("Hallo", lang="de", source=source, tg_message_id=7, has_media=has_media)
    assert (PROTECTED_NOTE in part) is (has_media and protected)


@pytest.mark.parametrize("text", ["", "   \n  "])
def test_empty_translation_has_no_parts(text: str) -> None:
    assert render_parts(text, lang="de", source=CHANNEL, tg_message_id=7) == []


def test_limit_too_small_is_rejected() -> None:
    with pytest.raises(ValueError, match="limit"):
        render_parts("Hallo", lang="de", source=CHANNEL, tg_message_id=7, limit=100)


def test_long_translation_is_numbered_and_only_the_last_part_links() -> None:
    text = "\n\n".join(f"Absatz {n}. " + "Wort " * 150 for n in range(20))
    parts = render_parts(text, lang="de", source=CHANNEL, tg_message_id=7, is_correction=True)
    total = len(parts)
    assert total > 1
    for number, part in enumerate(parts, 1):
        assert utf16_len(part) <= 4096
        assert part.startswith("[de]")
        assert f"({number}/{total})\n" in part.split("\n", 1)[0] + "\n"
        assert (CORRECTION_MARK in part) is (number == 1)
        assert ("↗ https://t.me/c/1234567890/7" in part) is (number == total)


def test_astral_characters_are_counted_as_two_code_units() -> None:
    text = " ".join(["😀😀😀😀."] * 2000)  # 8000 emoji: 16000 UTF-16 code units
    parts = render_parts(text, lang="fa", source=CHANNEL, tg_message_id=7)
    assert len(parts) > 1
    assert all(utf16_len(part) <= 4096 for part in parts)
    assert sum(part.count("😀") for part in parts) == 8000  # nothing lost or repeated
