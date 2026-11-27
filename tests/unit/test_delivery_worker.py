"""Delivery worker rules with a fake bot and a fake store (FR-016..FR-021, FR-037..FR-040).

No database, no network: the Bot API is an in-memory fake that records every call and can be
told to fail. Covers forum on/off, a bot without rights, rate limits, long texts, corrections
of edited messages and deleted sources.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field, replace

import pytest
from structlog.testing import capture_logs

from polytranslate.db.models import BotStatus, ChatKind, DeliveryStatus, OutboxStatus
from polytranslate.delivery import bot as api
from polytranslate.delivery.bot import ChatState, DeliveryError, MediaUpload, MemberStatus
from polytranslate.delivery.destinations import CheckReason, CheckResult, check_destination
from polytranslate.delivery.ratelimit import SendLimiter
from polytranslate.delivery.render import CORRECTION_MARK, SourceInfo, render_parts
from polytranslate.delivery.worker import (
    DeliveryConfig,
    DeliveryContext,
    DeliveryJobRef,
    DeliveryWorker,
    DestinationRef,
    TopicRef,
)
from polytranslate.jobs import kinds
from polytranslate.jobs.outcome import JobOutcome
from polytranslate.jobs.retry import RetryPolicy

# Built by concatenation so it is easy to spot if it ever leaks into a log line.
SECRET_TEXT = "private-" + "translated-body"
JOB_ID = 51
USER = 7
TRANSLATION = 300
SOURCE_ID = 11
TG_MESSAGE = 55
GROUP_CHAT = -100777
FAST_RETRY = RetryPolicy(base_s=0.01, max_s=0.02, jitter=0.0)
SOURCE = SourceInfo(
    tg_chat_id=-1001234567,
    kind=ChatKind.CHANNEL,
    title="News Channel",
    username="newsch",
    is_protected=False,
)
LONG_TEXT = "\n\n".join(" ".join(["word"] * 400) for _ in range(6))  # ~12k chars: 3+ parts


def _job(**overrides: object) -> DeliveryJobRef:
    values: dict[str, object] = {
        "job_id": JOB_ID,
        "kind": kinds.DELIVER_TRANSLATION,
        "status": OutboxStatus.DISPATCHED,
        "attempts": 1,
        "user_id": USER,
        "translation_id": TRANSLATION,
    }
    values.update(overrides)
    return DeliveryJobRef(**values)  # type: ignore[arg-type]


def _dest(**overrides: object) -> DestinationRef:
    values: dict[str, object] = {
        "destination_id": 1,
        "tg_chat_id": GROUP_CHAT,
        "bot_status": BotStatus.OK,
        "is_forum": True,
        "can_manage_topics": True,
    }
    values.update(overrides)
    return DestinationRef(**values)  # type: ignore[arg-type]


def _ctx(*destinations: DestinationRef, **overrides: object) -> DeliveryContext:
    values: dict[str, object] = {
        "user_id": USER,
        "translation_id": TRANSLATION,
        "user_source_id": SOURCE_ID,
        "lang": "de",
        "text": SECRET_TEXT,
        "is_deleted": False,
        "is_correction": False,
        "has_media": False,
        "tg_message_id": TG_MESSAGE,
        "source": SOURCE,
        "destinations": destinations or (_dest(),),
    }
    values.update(overrides)
    return DeliveryContext(**values)  # type: ignore[arg-type]


def _admin_state(**overrides: object) -> ChatState:
    values: dict[str, object] = {
        "chat_type": "supergroup",
        "title": "Translations",
        "is_forum": True,
        "member_status": MemberStatus.ADMINISTRATOR,
        "can_send": True,
        "can_manage_topics": True,
    }
    values.update(overrides)
    return ChatState(**values)  # type: ignore[arg-type]


@dataclass(frozen=True, slots=True)
class Sent:
    chat_id: int
    text: str
    topic_id: int | None
    reply_to: int | None


@dataclass(frozen=True, slots=True)
class MediaSent:
    chat_id: int
    items: tuple[MediaUpload, ...]
    caption: str | None
    topic_id: int | None
    reply_to: int | None


class FakeBot:
    """Records every Bot API call; ``fail[op]`` is a queue of errors (None = succeed)."""

    def __init__(self, state: ChatState | None = None) -> None:
        self.state = state or _admin_state()
        self.sent: list[Sent] = []
        self.media: list[MediaSent] = []
        self.created: list[tuple[int, str]] = []
        self.renamed: list[tuple[int, int, str]] = []
        self.inspected: list[int] = []
        self.fail: dict[str, list[DeliveryError | None]] = defaultdict(list)
        self._message_id = 1000
        self._topic_id = 500

    def _maybe_fail(self, op: str) -> None:
        if self.fail[op]:
            error = self.fail[op].pop(0)
            if error is not None:
                raise error

    async def send_text(
        self, chat_id: int, text: str, *, topic_id: int | None = None, reply_to: int | None = None
    ) -> int:
        self._maybe_fail("send")
        self._message_id += 1
        self.sent.append(Sent(chat_id, text, topic_id, reply_to))
        return self._message_id

    async def send_media(
        self,
        chat_id: int,
        items: Sequence[MediaUpload],
        *,
        caption: str | None = None,
        topic_id: int | None = None,
        reply_to: int | None = None,
    ) -> int:
        self._maybe_fail("media")
        first = self._message_id + 1
        self._message_id += len(items)
        self.media.append(MediaSent(chat_id, tuple(items), caption, topic_id, reply_to))
        return first

    async def create_topic(self, chat_id: int, name: str) -> int:
        self._maybe_fail("create")
        self._topic_id += 1
        self.created.append((chat_id, name))
        return self._topic_id

    async def rename_topic(self, chat_id: int, topic_id: int, name: str) -> None:
        self._maybe_fail("rename")
        self.renamed.append((chat_id, topic_id, name))

    async def inspect_chat(self, chat_id: int) -> ChatState:
        self.inspected.append(chat_id)
        self._maybe_fail("inspect")
        return self.state

    async def aclose(self) -> None:
        return None


@dataclass(frozen=True, slots=True)
class Part:
    status: DeliveryStatus
    tg_message_id: int | None
    tg_topic_id: int | None
    error_code: str | None


@dataclass
class FakeStore:
    job: DeliveryJobRef | None = field(default_factory=_job)
    ctx: DeliveryContext | None = field(default_factory=_ctx)
    parts: dict[tuple[int, int], Part] = field(default_factory=dict)
    checks: list[tuple[int, CheckResult]] = field(default_factory=list)
    updates: list[tuple[int, dict[str, object]]] = field(default_factory=list)
    topics: dict[int, TopicRef] = field(default_factory=dict)
    job_events: list[tuple[str, str]] = field(default_factory=list)
    retry_delays: list[float] = field(default_factory=list)
    migrate_ok: bool = True

    async def load_job(self, job_id: int) -> DeliveryJobRef | None:
        return self.job

    async def load_context(self, user_id: int, translation_id: int) -> DeliveryContext | None:
        return self.ctx

    async def save_check(self, user_id: int, destination_id: int, result: CheckResult) -> None:
        self.checks.append((destination_id, result))

    async def update_destination(
        self,
        user_id: int,
        destination_id: int,
        *,
        bot_status: BotStatus | None = None,
        is_forum: bool | None = None,
        can_manage_topics: bool | None = None,
        tg_chat_id: int | None = None,
    ) -> bool:
        changes: dict[str, object] = {
            key: value
            for key, value in {
                "bot_status": bot_status,
                "is_forum": is_forum,
                "can_manage_topics": can_manage_topics,
                "tg_chat_id": tg_chat_id,
            }.items()
            if value is not None
        }
        if tg_chat_id is not None and not self.migrate_ok:
            return False
        self.updates.append((destination_id, changes))
        return True

    async def save_topic(
        self,
        user_id: int,
        destination_id: int,
        user_source_id: int,
        *,
        tg_topic_id: int,
        name: str,
        replaces: int | None,
    ) -> int:
        existing = self.topics.get(destination_id)
        if existing is not None and replaces is None:
            return existing.tg_topic_id  # another worker won the race
        self.topics[destination_id] = TopicRef(tg_topic_id, name)
        return tg_topic_id

    async def save_topic_name(
        self, user_id: int, destination_id: int, user_source_id: int, name: str
    ) -> None:
        self.topics[destination_id] = TopicRef(self.topics[destination_id].tg_topic_id, name)

    async def save_part(
        self,
        user_id: int,
        translation_id: int,
        destination_id: int,
        part_no: int,
        *,
        status: DeliveryStatus,
        tg_message_id: int | None = None,
        tg_topic_id: int | None = None,
        error_code: str | None = None,
    ) -> None:
        old = self.parts.get((destination_id, part_no))
        if old is not None and old.status is DeliveryStatus.SENT:
            return  # a sent part is final
        self.parts[(destination_id, part_no)] = Part(status, tg_message_id, tg_topic_id, error_code)

    async def complete_job(self, job_id: int) -> bool:
        self.job_events.append(("complete", ""))
        return True

    async def retry_job(self, job_id: int, *, delay_s: float, error_code: str) -> bool:
        self.job_events.append(("retry", error_code))
        self.retry_delays.append(delay_s)
        return True

    async def fail_job(self, job_id: int, *, error_code: str) -> bool:
        self.job_events.append(("fail", error_code))
        return True

    def status(self, destination_id: int = 1, part_no: int = 1) -> DeliveryStatus:
        return self.parts[(destination_id, part_no)].status


def _worker(store: FakeStore, bot: FakeBot, **config: object) -> DeliveryWorker:
    values: dict[str, object] = {"retry": FAST_RETRY, "max_attempts": 3}
    values.update(config)
    return DeliveryWorker(
        store,
        bot,
        SendLimiter(),
        config=DeliveryConfig(**values),  # type: ignore[arg-type]
    )


def _error(code: str, *, retryable: bool = False, **extra: object) -> DeliveryError:
    return DeliveryError(code, retryable=retryable, **extra)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- forum and topics
async def test_forum_gets_one_topic_named_after_the_source() -> None:
    store, bot = FakeStore(), FakeBot()
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.DONE
    assert bot.created == [(GROUP_CHAT, "News Channel")]
    assert store.topics[1].tg_topic_id == 501
    [sent] = bot.sent
    assert sent.topic_id == 501
    assert sent.text.startswith("[de]\n")
    assert sent.text.endswith(f"https://t.me/newsch/{TG_MESSAGE}")
    part = store.parts[(1, 1)]
    assert part == Part(DeliveryStatus.SENT, 1001, 501, None)
    assert store.job_events == [("complete", "")]


async def test_existing_topic_is_reused() -> None:
    dest = _dest(topic=TopicRef(77, "News Channel"))
    store, bot = FakeStore(ctx=_ctx(dest)), FakeBot()
    await _worker(store, bot).handle(JOB_ID)
    assert bot.created == []
    assert bot.renamed == []
    assert [sent.topic_id for sent in bot.sent] == [77]


async def test_renamed_source_renames_its_topic() -> None:
    dest = _dest(topic=TopicRef(77, "Old name"))
    store, bot = FakeStore(ctx=_ctx(dest)), FakeBot()
    store.topics[1] = TopicRef(77, "Old name")
    await _worker(store, bot).handle(JOB_ID)
    assert bot.renamed == [(GROUP_CHAT, 77, "News Channel")]
    assert store.topics[1].name == "News Channel"


async def test_failed_rename_never_stops_delivery() -> None:
    dest = _dest(topic=TopicRef(77, "Old name"))
    store, bot = FakeStore(ctx=_ctx(dest)), FakeBot()
    bot.fail["rename"] = [_error(api.MISSING_RIGHTS)]
    with capture_logs() as logs:
        assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.DONE
    assert [sent.topic_id for sent in bot.sent] == [77]
    assert store.status() is DeliveryStatus.SENT
    assert any(entry["event"] == "topic_rename_failed" for entry in logs)


async def test_topic_template_is_used() -> None:
    store, bot = FakeStore(), FakeBot()
    await _worker(store, bot, topic_template="{title} | @{username}").handle(JOB_ID)
    assert bot.created == [(GROUP_CHAT, "News Channel | @newsch")]


async def test_deleted_topic_is_recreated() -> None:
    dest = _dest(topic=TopicRef(77, "News Channel"))
    store, bot = FakeStore(ctx=_ctx(dest)), FakeBot()
    store.topics[1] = TopicRef(77, "News Channel")
    bot.fail["send"] = [_error(api.TOPIC_MISSING)]
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.DONE
    assert bot.created == [(GROUP_CHAT, "News Channel")]
    assert store.topics[1].tg_topic_id == 501
    assert [sent.topic_id for sent in bot.sent] == [501]
    assert store.parts[(1, 1)].tg_topic_id == 501


async def test_closed_topic_falls_back_to_general() -> None:
    dest = _dest(topic=TopicRef(77, "News Channel"))
    store, bot = FakeStore(ctx=_ctx(dest)), FakeBot()
    bot.fail["send"] = [_error(api.TOPIC_CLOSED)]
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.DONE
    assert [sent.topic_id for sent in bot.sent] == [None]


async def test_group_that_turned_topics_off_gets_plain_sends() -> None:
    dest = _dest(topic=TopicRef(77, "News Channel"))
    store, bot = FakeStore(ctx=_ctx(dest)), FakeBot()
    bot.fail["send"] = [_error(api.NOT_FORUM)]
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.DONE
    assert [sent.topic_id for sent in bot.sent] == [None]
    assert (1, {"is_forum": False}) in store.updates


async def test_topic_race_uses_the_stored_topic() -> None:
    store, bot = FakeStore(), FakeBot()
    store.topics[1] = TopicRef(90, "News Channel")  # written by another worker meanwhile
    with capture_logs() as logs:
        await _worker(store, bot).handle(JOB_ID)
    assert [sent.topic_id for sent in bot.sent] == [90]
    assert any(entry["event"] == "topic_race" for entry in logs)


# --------------------------------------------------------------------------- no forum (DEC-06)
async def test_group_without_forum_gets_plain_sends() -> None:
    store, bot = FakeStore(ctx=_ctx(_dest(is_forum=False, can_manage_topics=False))), FakeBot()
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.DONE
    assert bot.created == []
    assert [sent.topic_id for sent in bot.sent] == [None]
    assert store.parts[(1, 1)].tg_topic_id is None


async def test_forum_without_topic_rights_gets_plain_sends() -> None:
    store, bot = FakeStore(ctx=_ctx(_dest(can_manage_topics=False))), FakeBot()
    await _worker(store, bot).handle(JOB_ID)
    assert bot.created == []
    assert [sent.topic_id for sent in bot.sent] == [None]


async def test_topic_rights_lost_on_create_fall_back_and_are_remembered() -> None:
    store, bot = FakeStore(), FakeBot()
    bot.fail["create"] = [_error(api.MISSING_RIGHTS)]
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.DONE
    assert [sent.topic_id for sent in bot.sent] == [None]
    assert (1, {"can_manage_topics": False}) in store.updates


async def test_basic_group_migrated_to_supergroup_is_followed() -> None:
    dest = _dest(is_forum=False, can_manage_topics=False)
    store, bot = FakeStore(ctx=_ctx(dest)), FakeBot()
    bot.fail["send"] = [_error(api.CHAT_MIGRATED, retryable=True, migrate_to_chat_id=-100999)]
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.DONE
    assert [sent.chat_id for sent in bot.sent] == [-100999]
    assert (1, {"tg_chat_id": -100999}) in store.updates


async def test_migration_onto_a_known_group_is_retried_not_merged() -> None:
    dest = _dest(is_forum=False, can_manage_topics=False)
    store, bot = FakeStore(ctx=_ctx(dest), migrate_ok=False), FakeBot()
    bot.fail["send"] = [_error(api.CHAT_MIGRATED, retryable=True, migrate_to_chat_id=-100999)]
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.RETRY
    assert bot.sent == []


# --------------------------------------------------------------------------- bot checks and rights
async def test_unchecked_destination_is_checked_before_first_use() -> None:
    store, bot = FakeStore(ctx=_ctx(_dest(bot_status=BotStatus.PENDING))), FakeBot()
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.DONE
    assert bot.inspected == [GROUP_CHAT]
    [(destination_id, result)] = store.checks
    assert destination_id == 1
    assert result.reason is CheckReason.OK
    assert result.uses_topics
    assert [sent.topic_id for sent in bot.sent] == [501]


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (_admin_state(member_status=MemberStatus.LEFT), "destination_removed"),
        (_admin_state(member_status=MemberStatus.KICKED), "destination_removed"),
        (
            _admin_state(member_status=MemberStatus.RESTRICTED, can_send=False),
            "destination_missing_rights",
        ),
        (_admin_state(chat_type="channel"), "destination_pending"),
    ],
)
async def test_bot_without_access_sends_nothing(state: ChatState, expected: str) -> None:
    store, bot = FakeStore(ctx=_ctx(_dest(bot_status=BotStatus.PENDING))), FakeBot(state)
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.DONE
    assert bot.sent == []
    assert store.parts[(1, 1)] == Part(DeliveryStatus.SKIPPED, None, None, expected)


@pytest.mark.parametrize("status", [BotStatus.REMOVED, BotStatus.MISSING_RIGHTS])
async def test_known_bad_destination_is_skipped_without_calls(status: BotStatus) -> None:
    store, bot = FakeStore(ctx=_ctx(_dest(bot_status=status))), FakeBot()
    await _worker(store, bot).handle(JOB_ID)
    assert bot.inspected == []
    assert bot.sent == []
    assert store.parts[(1, 1)].error_code == f"destination_{status.value}"


async def test_lost_send_rights_fail_the_part_and_are_remembered() -> None:
    store, bot = FakeStore(ctx=_ctx(_dest(is_forum=False))), FakeBot()
    bot.fail["send"] = [_error(api.MISSING_RIGHTS)]
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.DONE  # never retried
    assert store.parts[(1, 1)] == Part(DeliveryStatus.FAILED, None, None, api.MISSING_RIGHTS)
    assert (1, {"bot_status": BotStatus.MISSING_RIGHTS}) in store.updates
    assert store.job_events == [("complete", "")]


async def test_bot_removed_from_group_is_remembered() -> None:
    store, bot = FakeStore(ctx=_ctx(_dest(is_forum=False))), FakeBot()
    bot.fail["send"] = [_error(api.BOT_REMOVED)]
    await _worker(store, bot).handle(JOB_ID)
    assert (1, {"bot_status": BotStatus.REMOVED}) in store.updates


async def test_one_bad_destination_does_not_hold_up_another() -> None:
    first = _dest(destination_id=1, is_forum=False)
    second = _dest(destination_id=2, tg_chat_id=-100888, is_forum=False)
    store, bot = FakeStore(ctx=_ctx(first, second)), FakeBot()
    bot.fail["send"] = [_error(api.MISSING_RIGHTS)]
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.DONE
    assert store.status(1) is DeliveryStatus.FAILED
    assert store.status(2) is DeliveryStatus.SENT
    assert [sent.chat_id for sent in bot.sent] == [-100888]


async def test_check_destination_reports_topic_rights() -> None:
    result = await check_destination(FakeBot(_admin_state(can_manage_topics=False)), GROUP_CHAT)
    assert result.bot_status is BotStatus.OK
    assert result.is_forum
    assert not result.uses_topics


async def test_check_destination_lets_temporary_errors_through() -> None:
    bot = FakeBot()
    bot.fail["inspect"] = [_error(api.NETWORK, retryable=True)]
    with pytest.raises(DeliveryError):
        await check_destination(bot, GROUP_CHAT)


async def test_unknown_chat_is_removed() -> None:
    bot = FakeBot()
    bot.fail["inspect"] = [_error(api.CHAT_NOT_FOUND)]
    result = await check_destination(bot, GROUP_CHAT)
    assert result.bot_status is BotStatus.REMOVED
    assert result.reason is CheckReason.CHAT_NOT_FOUND


# --------------------------------------------------------------------------- retries and limits
async def test_temporary_error_schedules_a_retry() -> None:
    store, bot = FakeStore(), FakeBot()
    bot.fail["send"] = [_error(api.NETWORK, retryable=True)]
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.RETRY
    assert store.parts[(1, 1)] == Part(DeliveryStatus.RETRYING, None, None, api.NETWORK)
    assert store.job_events == [("retry", api.NETWORK)]


async def test_flood_wait_is_respected() -> None:
    store, bot = FakeStore(ctx=_ctx(_dest(is_forum=False))), FakeBot()
    bot.fail["send"] = [_error(api.FLOOD, retryable=True, retry_after_s=120.0)]
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.RETRY
    assert store.retry_delays[0] >= 120.0  # never earlier than Telegram asked for


async def test_last_attempt_fails_the_job_and_the_parts() -> None:
    store, bot = FakeStore(job=_job(attempts=3)), FakeBot()
    bot.fail["send"] = [_error(api.SERVER, retryable=True)]
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.FAILED
    assert store.status() is DeliveryStatus.FAILED
    assert store.job_events == [("fail", api.SERVER)]


async def test_temporary_error_while_creating_a_topic_retries() -> None:
    store, bot = FakeStore(), FakeBot()
    bot.fail["create"] = [_error(api.NETWORK, retryable=True)]
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.RETRY
    assert bot.sent == []
    assert store.status() is DeliveryStatus.RETRYING


async def test_slow_send_slot_becomes_a_retry() -> None:
    async def no_sleep(_: float) -> None:
        raise AssertionError("must not wait that long")

    store, bot = FakeStore(ctx=_ctx(_dest(is_forum=False))), FakeBot()
    limiter = SendLimiter(per_chat_per_minute=1, max_wait_s=5.0, sleep=no_sleep)
    await limiter.acquire(GROUP_CHAT)  # the only slot of this minute is already used
    worker = DeliveryWorker(
        store,
        bot,
        limiter,
        config=DeliveryConfig(retry=FAST_RETRY),
    )
    assert await worker.handle(JOB_ID) is JobOutcome.RETRY
    assert bot.sent == []
    assert store.job_events[0][1] == api.FLOOD
    assert store.retry_delays[0] > 50  # the minute window is nearly a minute away


# --------------------------------------------------------------------------- long texts
async def test_long_translation_is_split_into_labelled_parts() -> None:
    store, bot = FakeStore(ctx=_ctx(text=LONG_TEXT)), FakeBot()
    expected = render_parts(LONG_TEXT, lang="de", source=SOURCE, tg_message_id=TG_MESSAGE)
    assert len(expected) >= 3
    await _worker(store, bot).handle(JOB_ID)
    assert [sent.text for sent in bot.sent] == expected
    assert bot.sent[0].text.startswith(f"[de] (1/{len(expected)})")
    assert all(store.status(1, n) is DeliveryStatus.SENT for n in range(1, len(expected) + 1))
    assert len({sent.topic_id for sent in bot.sent}) == 1  # all parts in the same topic


async def test_partly_sent_translation_resumes_without_repeats() -> None:
    store, bot = FakeStore(ctx=_ctx(_dest(is_forum=False), text=LONG_TEXT)), FakeBot()
    bot.fail["send"] = [None, _error(api.NETWORK, retryable=True)]
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.RETRY
    assert store.status(1, 1) is DeliveryStatus.SENT
    assert store.status(1, 2) is DeliveryStatus.RETRYING
    total = len(render_parts(LONG_TEXT, lang="de", source=SOURCE, tg_message_id=TG_MESSAGE))

    # Next attempt: the store now reports part 1 as finished.
    store.ctx = _ctx(_dest(is_forum=False, finished_parts=frozenset({1})), text=LONG_TEXT)
    store.job = _job(attempts=2)
    bot.sent.clear()
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.DONE
    assert len(bot.sent) == total - 1
    assert bot.sent[0].text.startswith(f"[de] (2/{total})")
    assert all(store.status(1, n) is DeliveryStatus.SENT for n in range(1, total + 1))


async def test_fully_delivered_translation_is_not_sent_again() -> None:
    dest = _dest(finished_parts=frozenset({1}))
    store, bot = FakeStore(ctx=_ctx(dest)), FakeBot()
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.DONE
    assert bot.sent == []
    assert bot.created == []


# --------------------------------------------------------------------------- edits and deletes
async def test_correction_is_marked_and_replies_to_the_original() -> None:
    dest = _dest(is_forum=False, reply_to=900)
    store, bot = FakeStore(ctx=_ctx(dest, is_correction=True)), FakeBot()
    await _worker(store, bot).handle(JOB_ID)
    [sent] = bot.sent
    assert sent.reply_to == 900
    assert sent.text.startswith(f"[de] {CORRECTION_MARK}\n")


async def test_correction_without_delivered_original_is_still_sent() -> None:
    store, bot = FakeStore(ctx=_ctx(_dest(is_forum=False), is_correction=True)), FakeBot()
    await _worker(store, bot).handle(JOB_ID)
    [sent] = bot.sent
    assert sent.reply_to is None
    assert CORRECTION_MARK in sent.text


async def test_only_the_first_part_of_a_correction_replies() -> None:
    dest = _dest(is_forum=False, reply_to=900)
    store, bot = FakeStore(ctx=_ctx(dest, is_correction=True, text=LONG_TEXT)), FakeBot()
    await _worker(store, bot).handle(JOB_ID)
    assert [sent.reply_to for sent in bot.sent][:2] == [900, None]
    assert CORRECTION_MARK not in bot.sent[1].text


async def test_deleted_source_message_is_not_delivered() -> None:
    store, bot = FakeStore(ctx=_ctx(is_deleted=True)), FakeBot()
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.DONE
    assert bot.sent == []
    assert store.parts[(1, 1)] == Part(DeliveryStatus.SKIPPED, None, None, "source_deleted")


async def test_empty_translation_is_skipped() -> None:
    store, bot = FakeStore(ctx=_ctx(text="   ")), FakeBot()
    await _worker(store, bot).handle(JOB_ID)
    assert bot.sent == []
    assert store.parts[(1, 1)].error_code == "no_text"


# --------------------------------------------------------------------------- job bookkeeping
async def test_missing_job() -> None:
    store = FakeStore(job=None)
    assert await _worker(store, FakeBot()).handle(JOB_ID) is JobOutcome.MISSING


@pytest.mark.parametrize("status", [OutboxStatus.DONE, OutboxStatus.FAILED])
async def test_finished_job_is_left_alone(status: OutboxStatus) -> None:
    store, bot = FakeStore(job=_job(status=status)), FakeBot()
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.ALREADY_FINISHED
    assert bot.sent == []


@pytest.mark.parametrize(
    "job",
    [_job(kind=kinds.TRANSLATE_MESSAGE), _job(user_id=None), _job(translation_id=None)],
)
async def test_invalid_job_is_failed(job: DeliveryJobRef) -> None:
    store = FakeStore(job=job)
    assert await _worker(store, FakeBot()).handle(JOB_ID) is JobOutcome.FAILED
    assert store.job_events == [("fail", "bad_job")]


async def test_gone_translation_completes_the_job() -> None:
    store, bot = FakeStore(ctx=None), FakeBot()
    assert await _worker(store, bot).handle(JOB_ID) is JobOutcome.DONE
    assert store.job_events == [("complete", "")]


async def test_user_without_destination_completes_the_job() -> None:
    store = FakeStore(ctx=replace(_ctx(), destinations=()))
    assert await _worker(store, FakeBot()).handle(JOB_ID) is JobOutcome.DONE
    assert store.parts == {}


async def test_message_text_never_reaches_the_logs() -> None:
    store, bot = FakeStore(), FakeBot()
    bot.fail["send"] = [_error(api.TOPIC_MISSING), _error(api.NETWORK, retryable=True)]
    with capture_logs() as logs:
        await _worker(store, bot).handle(JOB_ID)
    assert logs
    assert SECRET_TEXT not in repr(logs)


def test_delivery_config_is_validated() -> None:
    with pytest.raises(ValueError, match="max_attempts"):
        DeliveryConfig(max_attempts=0)
    with pytest.raises(ValueError, match="template"):
        DeliveryConfig(topic_template="{text}")
