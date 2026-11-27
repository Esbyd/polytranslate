"""Media rules that do not depend on Telegram or the database (FR-036, FR-038, P0-08, C-11).

* :class:`MediaInfo` is the metadata the listener reads from a source message. No file is
  downloaded at ingest time; the media worker fetches only what :func:`decide` lets through.
* :func:`decide` applies the size limit and the protected-content rule. Protected sources
  (``noforwards``) get their text and caption translated, but the media is never reposted.
* :func:`send_as` picks the Bot API method family: photos above the photo limit go out as
  documents instead of failing.

Limits follow the Bot API documentation (cloud server): photos up to 10 MB, other uploads up
to 50 MB. They are decimal megabytes on purpose, the smaller reading of "MB".
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Final

from polytranslate.db.models import MediaStatus

MB: Final = 1_000_000
BOT_UPLOAD_MAX_BYTES: Final = 50 * MB
BOT_PHOTO_MAX_BYTES: Final = 10 * MB
ALBUM_MAX_ITEMS: Final = 10  # Telegram albums and Bot API media groups hold 2 to 10 items


class MediaKind(enum.StrEnum):
    PHOTO = "photo"
    VIDEO = "video"
    DOCUMENT = "document"  # any other file: audio, voice, archives, GIFs, ...


class MediaSkip(enum.StrEnum):
    """Why a media item is not reposted. Stored in ``message_media.error_code``."""

    TOO_LARGE = "too_large"
    PROTECTED = "protected"


class MediaFailure(enum.StrEnum):
    """Why an allowed media item has no file. Stored in ``message_media.error_code``."""

    DOWNLOAD_FAILED = "download_failed"  # network or flood errors until the attempts ran out
    STORAGE_ERROR = "storage_error"  # the media volume could not be written
    SOURCE_GONE = "source_gone"  # the message or its media was deleted before the download
    SOURCE_INACTIVE = "source_inactive"  # the source was paused or removed meanwhile
    EXPIRED = "expired"  # not fetched within the TTL (DEC-04)


@dataclass(frozen=True, slots=True)
class MediaJob:
    """A pending media item the listener still has to download."""

    media_id: int
    user_source_id: int
    tg_message_id: int
    attempts: int = 0


@dataclass(frozen=True, slots=True)
class MediaInfo:
    kind: MediaKind
    # Stable Telegram id of the photo/document ("photo:123"); not a Bot API file_id.
    file_unique_id: str
    size_bytes: int | None = None  # None when Telegram does not say
    mime_type: str | None = None
    file_name: str | None = None

    def __post_init__(self) -> None:
        if not self.file_unique_id:
            raise ValueError("file_unique_id must not be empty")
        if self.size_bytes is not None and self.size_bytes < 0:
            raise ValueError("size_bytes must not be negative")


def decide(info: MediaInfo, *, is_protected: bool, max_bytes: int) -> MediaSkip | None:
    """Why the media must not be reposted, or None when it may be fetched and sent.

    Protected wins over size: such media is never downloaded at all (P0-08, NFR-020).
    An unknown size is allowed; the downloader enforces the limit while reading.
    """
    if is_protected:
        return MediaSkip.PROTECTED
    limit = min(max_bytes, BOT_UPLOAD_MAX_BYTES)
    if info.size_bytes is not None and info.size_bytes > limit:
        return MediaSkip.TOO_LARGE
    return None


def initial_status(skip: MediaSkip | None) -> MediaStatus:
    return MediaStatus.PENDING if skip is None else MediaStatus.SKIPPED


def upload_kind(kind: MediaKind, size_bytes: int | None) -> MediaKind:
    """The kind to send with: a photo over the Bot API photo limit becomes a document."""
    if kind is MediaKind.PHOTO and (size_bytes or 0) > BOT_PHOTO_MAX_BYTES:
        return MediaKind.DOCUMENT
    return kind


def send_as(info: MediaInfo) -> MediaKind:
    return upload_kind(info.kind, info.size_bytes)
