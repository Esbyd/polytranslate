"""The live delivery smoke script, run offline against the fake bot.

The live run needs a real bot and group; this checks the script's own logic first, so a FAIL
in the live run points at Telegram or the adapter and not at the script.
"""

from __future__ import annotations

import pytest

from polytranslate.apps import delivery_smoke as smoke
from polytranslate.delivery import bot as api
from polytranslate.delivery.bot import DeliveryError
from polytranslate.delivery.ratelimit import SendLimiter
from polytranslate.delivery.render import TEXT_LIMIT, SourceInfo
from polytranslate.delivery.worker import DeliveryConfig, DeliveryWorker
from tests.unit.test_delivery_worker import FakeBot, _admin_state

GROUP = -1001234567890


class SmokeBot(FakeBot):
    """The fake bot, plus Telegram's answers for an unknown chat and a deleted topic.

    It also records each reply the way Telegram reports it, as the live run's middleware does;
    ``drop_replies`` plays Telegram dropping a reply (``allow_sending_without_reply``).
    """

    def __init__(self, *args: object, drop_replies: bool = False, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.deleted: set[int] = set()
        self.recorder = smoke.ReplyRecorder()
        self.drop_replies = drop_replies

    async def send_text(
        self, chat_id: int, text: str, *, topic_id: int | None = None, reply_to: int | None = None
    ) -> int:
        if chat_id == smoke.UNKNOWN_CHAT:
            raise DeliveryError(api.CHAT_NOT_FOUND, retryable=False)
        if topic_id is not None and topic_id in self.deleted:
            raise DeliveryError(api.TOPIC_MISSING, retryable=False)
        message_id = await super().send_text(chat_id, text, topic_id=topic_id, reply_to=reply_to)
        self.recorder.replies[message_id] = None if self.drop_replies else reply_to
        return message_id


async def _run(
    bot: FakeBot, monkeypatch: pytest.MonkeyPatch, *, delete_error: str | None = None
) -> tuple[smoke.Report, smoke.MemoryStore]:
    async def fake_delete(token: str, chat_id: int, topic_id: int) -> str | None:
        if delete_error is None and isinstance(bot, SmokeBot):
            bot.deleted.add(topic_id)
        return delete_error

    monkeypatch.setattr(smoke, "_delete_topic", fake_delete)
    report, store = smoke.Report(), smoke.MemoryStore(GROUP)
    counting = smoke.CountingBot(bot, bot.recorder if isinstance(bot, SmokeBot) else None)
    worker = DeliveryWorker(store, counting, SendLimiter(), config=DeliveryConfig())
    await smoke._steps(report, store, counting, worker, "token")
    return report, store


async def test_forum_run_passes_every_check(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bot = SmokeBot()
    report, _ = await _run(bot, monkeypatch)
    out = capsys.readouterr().out
    assert report.ok, out
    assert "[SKIP]" not in out
    assert len(bot.created) == 2  # the first topic, then the one replacing the deleted topic
    assert len(bot.renamed) == 1
    assert all(s.topic_id is not None for s in bot.sent)  # a forum: everything in the topic


async def test_correction_replies_to_the_first_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = SmokeBot()
    await _run(bot, monkeypatch)
    (correction,) = [s for s in bot.sent if s.reply_to is not None]
    assert smoke.CORRECTED in correction.text
    assert correction.reply_to == 1001  # the fake bot's first message id: the short text


async def test_correction_whose_reply_telegram_dropped_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    report, _ = await _run(SmokeBot(drop_replies=True), monkeypatch)
    out = capsys.readouterr().out
    assert not report.ok
    assert "[FAIL] correction replies to the short text" in out


async def test_plain_group_skips_the_topic_steps(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bot = SmokeBot(_admin_state(is_forum=False, can_manage_topics=False))
    report, store = await _run(bot, monkeypatch)
    out = capsys.readouterr().out
    assert report.ok, out
    assert "[SKIP] topic rename and recreate" in out
    assert bot.created == []
    assert store.topic is None
    assert all(s.topic_id is None for s in bot.sent)


async def test_topic_that_cannot_be_deleted_is_a_skip_not_a_fail(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    report, _ = await _run(SmokeBot(), monkeypatch, delete_error="not enough rights")
    out = capsys.readouterr().out
    assert report.ok, out
    assert "[SKIP] deleted topic is recreated" in out


async def test_bot_without_rights_stops_early(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bot = SmokeBot(_admin_state(can_send=False))
    report, _ = await _run(bot, monkeypatch)
    assert not report.ok
    assert bot.sent == []
    assert "[FAIL] bot can post in the group" in capsys.readouterr().out


async def test_unknown_chat_that_accepts_messages_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    report, _ = await _run(FakeBot(), monkeypatch)  # the plain fake accepts every chat
    assert not report.ok
    assert "[FAIL] unknown chat is a permanent error" in capsys.readouterr().out


def test_long_text_needs_several_parts() -> None:
    from polytranslate.delivery.render import render_parts, utf16_len

    parts = render_parts(smoke.LONG, lang="en", source=_source(), tg_message_id=1, limit=TEXT_LIMIT)
    assert len(parts) >= smoke.MIN_LONG_PARTS
    assert all(utf16_len(part) <= TEXT_LIMIT for part in parts)


def _source() -> SourceInfo:
    from polytranslate.db.models import ChatKind

    return SourceInfo(GROUP, ChatKind.SUPERGROUP, smoke.TITLE, None, False)


def test_missing_token_exits_with_2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTGRES_PW", "test-only-pg")
    monkeypatch.setenv("REDIS_PW", "test-only-redis")
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    assert smoke.main(["--chat", str(GROUP)]) == 2
