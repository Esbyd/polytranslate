"""Media delivery (Phase 8): photos, videos, documents and albums with the translated caption.

Uses the fake bot and store of ``test_delivery_worker`` and a real :class:`MediaStorage` in a
temporary folder. Covers the caption rules, albums, the too-large / protected / missing
fallbacks, Telegram refusing a file, temporary upload errors and waiting for pending media.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import SendMessage
from structlog.testing import capture_logs

from polytranslate.db.models import DeliveryStatus, MediaStatus, TranslationStatus
from polytranslate.delivery import bot as api
from polytranslate.delivery.aiogram_bot import map_media_error
from polytranslate.delivery.ratelimit import SendLimiter
from polytranslate.delivery.render import (
    PROTECTED_NOTE,
    TOO_LARGE_NOTE,
    UNAVAILABLE_NOTE,
    source_footer,
)
from polytranslate.delivery.worker import (
    MEDIA_PENDING,
    DeliveryConfig,
    DeliveryWorker,
    MediaRef,
)
from polytranslate.domain.media import BOT_PHOTO_MAX_BYTES, MediaKind, MediaSkip
from polytranslate.jobs.outcome import JobOutcome
from polytranslate.media.storage import MediaStorage
from polytranslate.translation.providers import MockProvider
from tests.unit import test_translation_worker as tw
from tests.unit.test_delivery_worker import (
    FAST_RETRY,
    JOB_ID,
    LONG_TEXT,
    SECRET_TEXT,
    SOURCE,
    TG_MESSAGE,
    FakeBot,
    FakeStore,
    _ctx,
    _error,
    _job,
)

LINK = f"↗ https://t.me/{SOURCE.username}/{TG_MESSAGE}"


def _stored(
    root: Path,
    media_id: int,
    *,
    kind: MediaKind = MediaKind.PHOTO,
    tg_message_id: int = TG_MESSAGE,
    size: int = 1000,
    file_name: str | None = None,
) -> MediaRef:
    relative = f"7/{media_id}"
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"0123456789")
    return MediaRef(
        media_id=media_id,
        tg_message_id=tg_message_id,
        kind=kind,
        status=MediaStatus.STORED,
        storage_path=relative,
        size_bytes=size,
        file_name=file_name,
    )


def _not_stored(status: MediaStatus, code: str | None) -> MediaRef:
    return MediaRef(
        media_id=90, tg_message_id=TG_MESSAGE, kind=MediaKind.VIDEO, status=status, error_code=code
    )


def _worker(store: FakeStore, bot: FakeBot, root: Path | None) -> DeliveryWorker:
    return DeliveryWorker(
        store,
        bot,
        SendLimiter(),
        config=DeliveryConfig(retry=FAST_RETRY, max_attempts=3),
        storage=MediaStorage(root) if root is not None else None,
    )


# --------------------------------------------------------------------------- captions
async def test_photo_goes_out_with_the_translation_as_caption(tmp_path: Path) -> None:
    store = FakeStore(ctx=_ctx(has_media=True, media=(_stored(tmp_path, 1),)))
    bot = FakeBot()
    assert await _worker(store, bot, tmp_path).handle(JOB_ID) is JobOutcome.DONE
    assert bot.sent == []
    (sent,) = bot.media
    (item,) = sent.items
    assert item.kind is MediaKind.PHOTO
    assert item.path == (tmp_path / "7" / "1").resolve()
    assert sent.caption is not None
    assert sent.caption.startswith("[de]\n")
    assert SECRET_TEXT in sent.caption
    assert sent.caption.endswith(LINK)
    assert store.status() is DeliveryStatus.SENT
    assert store.job_events == [("complete", "")]


async def test_long_translation_follows_the_media_as_text(tmp_path: Path) -> None:
    store = FakeStore(ctx=_ctx(has_media=True, text=LONG_TEXT, media=(_stored(tmp_path, 1),)))
    bot = FakeBot()
    await _worker(store, bot, tmp_path).handle(JOB_ID)
    (sent,) = bot.media
    assert sent.caption == "[de]"
    assert len(bot.sent) >= 3
    assert bot.sent[-1].text.endswith(LINK)
    assert len(store.parts) == 1 + len(bot.sent)
    assert all(part.status is DeliveryStatus.SENT for part in store.parts.values())


async def test_media_without_caption_is_still_reposted(tmp_path: Path) -> None:
    store = FakeStore(ctx=_ctx(has_media=True, text=None, media=(_stored(tmp_path, 1),)))
    bot = FakeBot()
    assert await _worker(store, bot, tmp_path).handle(JOB_ID) is JobOutcome.DONE
    (sent,) = bot.media
    assert sent.caption == LINK
    assert bot.sent == []


async def test_photo_over_the_photo_limit_goes_as_document(tmp_path: Path) -> None:
    big = _stored(tmp_path, 1, size=BOT_PHOTO_MAX_BYTES + 1)
    store, bot = FakeStore(ctx=_ctx(has_media=True, media=(big,))), FakeBot()
    await _worker(store, bot, tmp_path).handle(JOB_ID)
    assert bot.media[0].items[0].kind is MediaKind.DOCUMENT


# --------------------------------------------------------------------------- albums
async def test_album_goes_out_as_one_media_group(tmp_path: Path) -> None:
    items = tuple(
        _stored(tmp_path, n, tg_message_id=TG_MESSAGE + n, kind=kind)
        for n, kind in ((3, MediaKind.VIDEO), (1, MediaKind.PHOTO), (2, MediaKind.PHOTO))
    )
    store, bot = FakeStore(ctx=_ctx(has_media=True, media=items)), FakeBot()
    await _worker(store, bot, tmp_path).handle(JOB_ID)
    (sent,) = bot.media
    assert [item.path.name for item in sent.items] == ["1", "2", "3"]  # source order
    assert sent.caption is not None
    assert SECRET_TEXT in sent.caption


async def test_documents_are_sent_apart_from_photos(tmp_path: Path) -> None:
    items = (
        _stored(tmp_path, 1, tg_message_id=TG_MESSAGE),
        _stored(tmp_path, 2, tg_message_id=TG_MESSAGE + 1, kind=MediaKind.DOCUMENT),
    )
    store, bot = FakeStore(ctx=_ctx(has_media=True, media=items)), FakeBot()
    await _worker(store, bot, tmp_path).handle(JOB_ID)
    assert [[item.kind for item in sent.items] for sent in bot.media] == [
        [MediaKind.PHOTO],
        [MediaKind.DOCUMENT],
    ]
    assert bot.media[0].caption is not None
    assert bot.media[1].caption is None
    assert [store.status(1, n) for n in (1, 2)] == [DeliveryStatus.SENT] * 2


async def test_album_member_without_text_sends_nothing() -> None:
    store = FakeStore(ctx=_ctx(has_media=True, text=None, album_member=True))
    bot = FakeBot()
    assert await _worker(store, bot, None).handle(JOB_ID) is JobOutcome.DONE
    assert bot.sent == []
    assert bot.media == []
    assert store.parts[(1, 1)].error_code == "no_text"


# --------------------------------------------------------------------------- fallbacks
@pytest.mark.parametrize(
    ("item", "note"),
    [
        (_not_stored(MediaStatus.SKIPPED, MediaSkip.TOO_LARGE.value), TOO_LARGE_NOTE),
        (_not_stored(MediaStatus.SKIPPED, MediaSkip.PROTECTED.value), PROTECTED_NOTE),
        (_not_stored(MediaStatus.FAILED, "download_failed"), UNAVAILABLE_NOTE),
        (_not_stored(MediaStatus.DELETED, None), UNAVAILABLE_NOTE),
    ],
)
async def test_media_that_is_not_reposted_is_noted(
    tmp_path: Path, item: MediaRef, note: str
) -> None:
    store, bot = FakeStore(ctx=_ctx(has_media=True, media=(item,))), FakeBot()
    assert await _worker(store, bot, tmp_path).handle(JOB_ID) is JobOutcome.DONE
    assert bot.media == []
    (sent,) = bot.sent
    assert SECRET_TEXT in sent.text
    assert sent.text.endswith(note)


async def test_stored_file_that_vanished_is_noted(tmp_path: Path) -> None:
    item = _stored(tmp_path, 1)
    (tmp_path / "7" / "1").unlink()  # the janitor was faster
    store, bot = FakeStore(ctx=_ctx(has_media=True, media=(item,))), FakeBot()
    await _worker(store, bot, tmp_path).handle(JOB_ID)
    assert bot.media == []
    assert bot.sent[0].text.endswith(UNAVAILABLE_NOTE)


async def test_media_only_message_without_its_file_still_says_so() -> None:
    item = _not_stored(MediaStatus.SKIPPED, MediaSkip.TOO_LARGE.value)
    store = FakeStore(ctx=_ctx(has_media=True, text=None, media=(item,)))
    bot = FakeBot()
    await _worker(store, bot, None).handle(JOB_ID)
    expected = source_footer(SOURCE, TG_MESSAGE, media_note=TOO_LARGE_NOTE)
    assert [sent.text for sent in bot.sent] == [expected]


async def test_without_storage_media_is_noted_not_sent(tmp_path: Path) -> None:
    store = FakeStore(ctx=_ctx(has_media=True, media=(_stored(tmp_path, 1),)))
    bot = FakeBot()
    await _worker(store, bot, None).handle(JOB_ID)
    assert bot.media == []
    assert bot.sent[0].text.endswith(UNAVAILABLE_NOTE)


async def test_media_path_outside_the_storage_is_refused(tmp_path: Path) -> None:
    item = MediaRef(
        media_id=1, tg_message_id=TG_MESSAGE, kind=MediaKind.PHOTO,
        status=MediaStatus.STORED, storage_path="../../etc/passwd",
    )  # fmt: skip
    store, bot = FakeStore(ctx=_ctx(has_media=True, media=(item,))), FakeBot()
    await _worker(store, bot, tmp_path).handle(JOB_ID)
    assert bot.media == []
    assert bot.sent[0].text.endswith(UNAVAILABLE_NOTE)


async def test_correction_does_not_repost_media(tmp_path: Path) -> None:
    ctx = _ctx(has_media=True, is_correction=True, media=(_stored(tmp_path, 1),))
    store, bot = FakeStore(ctx=ctx), FakeBot()
    await _worker(store, bot, tmp_path).handle(JOB_ID)
    assert bot.media == []
    assert len(bot.sent) == 1


@pytest.mark.parametrize(
    ("code", "note"),
    [
        (api.MEDIA_FORBIDDEN, UNAVAILABLE_NOTE),
        (api.MEDIA_REJECTED, UNAVAILABLE_NOTE),
        (api.MEDIA_MISSING, UNAVAILABLE_NOTE),
        (api.TOO_LARGE, TOO_LARGE_NOTE),
    ],
)
async def test_refused_media_falls_back_to_text(tmp_path: Path, code: str, note: str) -> None:
    store = FakeStore(ctx=_ctx(has_media=True, media=(_stored(tmp_path, 1),)))
    bot = FakeBot()
    bot.fail["media"] = [_error(code)]
    assert await _worker(store, bot, tmp_path).handle(JOB_ID) is JobOutcome.DONE
    assert bot.media == []
    (sent,) = bot.sent
    assert SECRET_TEXT in sent.text
    assert sent.text.endswith(note)
    assert store.status() is DeliveryStatus.SENT
    assert store.updates == []  # the group keeps its status: text still works there


async def test_refused_media_before_a_long_text_is_labelled(tmp_path: Path) -> None:
    store = FakeStore(ctx=_ctx(has_media=True, text=LONG_TEXT, media=(_stored(tmp_path, 1),)))
    bot = FakeBot()
    bot.fail["media"] = [_error(api.MEDIA_FORBIDDEN)]
    await _worker(store, bot, tmp_path).handle(JOB_ID)
    assert bot.sent[0].text == f"[de]\n{LINK}\n{UNAVAILABLE_NOTE}"
    assert len(bot.sent) >= 4
    assert all(part.status is DeliveryStatus.SENT for part in store.parts.values())


# --------------------------------------------------------------------------- retries
async def test_temporary_upload_error_retries(tmp_path: Path) -> None:
    store = FakeStore(ctx=_ctx(has_media=True, media=(_stored(tmp_path, 1),)))
    bot = FakeBot()
    bot.fail["media"] = [_error(api.NETWORK, retryable=True)]
    assert await _worker(store, bot, tmp_path).handle(JOB_ID) is JobOutcome.RETRY
    assert store.status() is DeliveryStatus.RETRYING
    assert store.job_events == [("retry", api.NETWORK)]
    assert bot.sent == []


async def test_flood_wait_on_upload_is_respected(tmp_path: Path) -> None:
    store = FakeStore(ctx=_ctx(has_media=True, media=(_stored(tmp_path, 1),)))
    bot = FakeBot()
    bot.fail["media"] = [_error(api.FLOOD, retryable=True, retry_after_s=40.0)]
    assert await _worker(store, bot, tmp_path).handle(JOB_ID) is JobOutcome.RETRY
    assert store.retry_delays[0] >= 40.0


async def test_upload_resumes_on_the_next_attempt_without_repeats(tmp_path: Path) -> None:
    ctx = _ctx(has_media=True, text=LONG_TEXT, media=(_stored(tmp_path, 1),))
    store, bot = FakeStore(ctx=ctx), FakeBot()
    bot.fail["send"] = [_error(api.SERVER, retryable=True)]  # the first text part fails
    assert await _worker(store, bot, tmp_path).handle(JOB_ID) is JobOutcome.RETRY
    assert len(bot.media) == 1
    finished = frozenset(n for (_, n), p in store.parts.items() if p.status is DeliveryStatus.SENT)
    dest = ctx.destinations[0]
    store.ctx = replace(ctx, destinations=(replace(dest, finished_parts=finished),))
    store.job = _job(attempts=2)
    assert await _worker(store, bot, tmp_path).handle(JOB_ID) is JobOutcome.DONE
    assert len(bot.media) == 1  # the photo is not sent twice


async def test_pending_media_waits_before_sending(tmp_path: Path) -> None:
    pending = _not_stored(MediaStatus.PENDING, None)
    store = FakeStore(ctx=_ctx(has_media=True, media=(pending,), media_wait_s=5.0))
    bot = FakeBot()
    assert await _worker(store, bot, tmp_path).handle(JOB_ID) is JobOutcome.RETRY
    assert store.job_events == [("retry", MEDIA_PENDING)]
    assert store.retry_delays[0] >= 5.0
    assert bot.sent == []
    assert store.parts == {}


async def test_last_attempt_sends_what_is_there(tmp_path: Path) -> None:
    pending = _not_stored(MediaStatus.PENDING, None)
    ctx = _ctx(has_media=True, media=(_stored(tmp_path, 1), pending), media_wait_s=5.0)
    store, bot = FakeStore(ctx=ctx, job=_job(attempts=3)), FakeBot()
    assert await _worker(store, bot, tmp_path).handle(JOB_ID) is JobOutcome.DONE
    (sent,) = bot.media
    assert sent.caption is not None
    assert sent.caption.endswith(UNAVAILABLE_NOTE)


async def test_text_and_file_names_never_reach_the_logs(tmp_path: Path) -> None:
    name = "secret-" + "file-name.pdf"
    item = _stored(tmp_path, 1, kind=MediaKind.DOCUMENT, file_name=name)
    store, bot = FakeStore(ctx=_ctx(has_media=True, media=(item,))), FakeBot()
    bot.fail["media"] = [_error(api.MEDIA_REJECTED)]
    with capture_logs() as logs:
        await _worker(store, bot, tmp_path).handle(JOB_ID)
    assert logs
    assert SECRET_TEXT not in repr(logs)
    assert name not in repr(logs)


# --------------------------------------------------------------------------- Bot API errors
_METHOD = SendMessage(chat_id=1, text="x")


@pytest.mark.parametrize(
    ("description", "code"),
    [
        ("Bad Request: CHAT_SEND_PHOTOS_FORBIDDEN", api.MEDIA_FORBIDDEN),
        ("Bad Request: not enough rights to send photos to the chat", api.MEDIA_FORBIDDEN),
        ("Bad Request: PHOTO_INVALID_DIMENSIONS", api.MEDIA_REJECTED),
        ("Bad Request: IMAGE_PROCESS_FAILED", api.MEDIA_REJECTED),
        ("Bad Request: not enough rights to send text messages to the chat", api.MISSING_RIGHTS),
        ("Bad Request: chat not found", api.CHAT_NOT_FOUND),
    ],
)
def test_media_errors_are_mapped(description: str, code: str) -> None:
    error = map_media_error(TelegramBadRequest(method=_METHOD, message=description))
    assert (error.code, error.retryable) == (code, False)


def test_flood_on_upload_stays_retryable() -> None:
    error = map_media_error(TelegramRetryAfter(method=_METHOD, message="Flood", retry_after=7))
    assert (error.code, error.retryable, error.retry_after_s) == (api.FLOOD, True, 7.0)


def test_source_footer_names_the_missing_media() -> None:
    assert source_footer(SOURCE, TG_MESSAGE, media_note=TOO_LARGE_NOTE) == (
        f"{LINK}\n{TOO_LARGE_NOTE}"
    )
    assert source_footer(SOURCE, TG_MESSAGE, media_note=None) == LINK


# --------------------------------------------------------------------------- translation side
async def test_media_without_text_is_delivered_without_an_engine() -> None:
    store = tw.FakeStore(ctx=tw._ctx(text=None, has_media=True))
    engine = MockProvider()
    assert await tw._worker(store, engine).handle(tw.JOB_ID) is JobOutcome.DONE
    assert store.media_only == ["de", "fr"]
    assert store.statuses == {}
    assert store.usage == []
    assert engine.calls == []


async def test_deleted_media_message_is_still_skipped() -> None:
    store = tw.FakeStore(ctx=tw._ctx(text=None, has_media=True, is_deleted=True))
    await tw._worker(store, MockProvider()).handle(tw.JOB_ID)
    assert store.media_only == []
    assert store.statuses["de"] == (TranslationStatus.SKIPPED, "source_deleted")
