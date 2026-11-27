"""Media rules and the Telethon media mapping (FR-036, FR-038, P0-08, C-11)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from polytranslate.db.models import MediaStatus
from polytranslate.domain.media import (
    BOT_PHOTO_MAX_BYTES,
    BOT_UPLOAD_MAX_BYTES,
    MB,
    MediaInfo,
    MediaKind,
    MediaSkip,
    decide,
    initial_status,
    send_as,
)
from polytranslate.listener import telethon_listener
from polytranslate.listener.events import IncomingMessage


def _info(kind: MediaKind = MediaKind.PHOTO, size: int | None = 1 * MB) -> MediaInfo:
    return MediaInfo(kind=kind, file_unique_id="photo:1", size_bytes=size)


# --------------------------------------------------------------------------- policy
def test_small_media_is_sent() -> None:
    assert decide(_info(), is_protected=False, max_bytes=BOT_UPLOAD_MAX_BYTES) is None


def test_media_over_the_limit_is_too_large() -> None:
    info = _info(MediaKind.VIDEO, size=20 * MB)
    assert decide(info, is_protected=False, max_bytes=10 * MB) is MediaSkip.TOO_LARGE
    assert decide(info, is_protected=False, max_bytes=20 * MB) is None  # limit is inclusive


def test_limit_is_capped_at_the_bot_api_maximum() -> None:
    info = _info(MediaKind.DOCUMENT, size=BOT_UPLOAD_MAX_BYTES + 1)
    assert decide(info, is_protected=False, max_bytes=10**12) is MediaSkip.TOO_LARGE


def test_unknown_size_is_allowed() -> None:
    assert decide(_info(size=None), is_protected=False, max_bytes=1) is None


def test_protected_wins_over_size() -> None:
    """P0-08: protected media is never downloaded, whatever its size."""
    assert decide(_info(size=1), is_protected=True, max_bytes=MB) is MediaSkip.PROTECTED
    huge = _info(size=BOT_UPLOAD_MAX_BYTES * 2)
    assert decide(huge, is_protected=True, max_bytes=MB) is MediaSkip.PROTECTED


def test_initial_status() -> None:
    assert initial_status(None) is MediaStatus.PENDING
    assert initial_status(MediaSkip.TOO_LARGE) is MediaStatus.SKIPPED
    assert initial_status(MediaSkip.PROTECTED) is MediaStatus.SKIPPED


def test_large_photo_is_sent_as_document() -> None:
    assert send_as(_info(size=BOT_PHOTO_MAX_BYTES)) is MediaKind.PHOTO
    assert send_as(_info(size=BOT_PHOTO_MAX_BYTES + 1)) is MediaKind.DOCUMENT
    assert send_as(_info(MediaKind.VIDEO, size=40 * MB)) is MediaKind.VIDEO


@pytest.mark.parametrize(("unique_id", "size"), [("", 1), ("photo:1", -1)])
def test_media_info_validation(unique_id: str, size: int) -> None:
    with pytest.raises(ValueError, match=r"file_unique_id|size_bytes"):
        MediaInfo(kind=MediaKind.PHOTO, file_unique_id=unique_id, size_bytes=size)


def test_media_metadata_requires_has_media() -> None:
    with pytest.raises(ValueError, match="has_media"):
        IncomingMessage(chat_id=1, message_id=1, date=datetime.now(UTC), media=_info())


# --------------------------------------------------------------------------- Telethon mapping
def _tg_message(**overrides: Any) -> Any:
    base: dict[str, Any] = {
        "chat_id": -1001,
        "id": 5,
        "date": datetime(2026, 11, 27, tzinfo=UTC),
        "message": "caption",
        "media": object(),
        "grouped_id": 77,
        "fwd_from": None,
        "noforwards": False,
        "sticker": None,
        "photo": None,
        "document": None,
        "video": None,
        "file": SimpleNamespace(size=2 * MB, mime_type="image/jpeg", name=None),
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_photo_is_mapped() -> None:
    incoming = telethon_listener._incoming(_tg_message(photo=SimpleNamespace(id=42)))
    assert incoming.has_media
    assert incoming.grouped_id == 77
    assert incoming.media == MediaInfo(
        kind=MediaKind.PHOTO, file_unique_id="photo:42", size_bytes=2 * MB, mime_type="image/jpeg"
    )


def test_video_and_document_are_mapped() -> None:
    document = SimpleNamespace(id=9)
    file = SimpleNamespace(size=3 * MB, mime_type="video/mp4", name="clip.mp4")
    video = telethon_listener._incoming(_tg_message(document=document, video=document, file=file))
    assert video.media is not None
    assert video.media.kind is MediaKind.VIDEO
    assert video.media.file_unique_id == "document:9"
    assert video.media.file_name == "clip.mp4"

    pdf = telethon_listener._incoming(
        _tg_message(document=document, file=SimpleNamespace(size=None, mime_type="", name=""))
    )
    assert pdf.media == MediaInfo(kind=MediaKind.DOCUMENT, file_unique_id="document:9")


@pytest.mark.parametrize(
    "overrides",
    [
        {"sticker": SimpleNamespace(id=1), "document": SimpleNamespace(id=1)},
        {},  # link preview, poll, location, ...: media without a file to repost
    ],
)
def test_other_media_has_no_metadata(overrides: dict[str, Any]) -> None:
    incoming = telethon_listener._incoming(_tg_message(**overrides))
    assert incoming.has_media
    assert incoming.media is None


def test_text_message_and_protected_flag() -> None:
    incoming = telethon_listener._incoming(_tg_message(media=None, noforwards=True))
    assert not incoming.has_media
    assert incoming.media is None
    assert incoming.is_protected
