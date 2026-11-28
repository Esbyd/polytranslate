"""Listener rules with a fake store and a fake Telegram (FR-022..FR-027, ADR-0011).

No network, no Telethon, no database. Timings are tiny but real, so lease renewal and
reconnect backoff run exactly as in production.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from polytranslate.db.models import ChatKind, MediaStatus
from polytranslate.db.pipeline import IngestOutcome, IngestResult, LeaseLostError
from polytranslate.domain.media import MediaFailure, MediaJob, MediaSkip
from polytranslate.jobs.retry import RetryPolicy
from polytranslate.listener.events import (
    EventHandler,
    IncomingMessage,
    ListenerConnectionError,
    ListenerEvent,
    SourceRef,
)
from polytranslate.listener.worker import (
    ListenerConfig,
    ListenerExit,
    ShardSupervisor,
    UserListener,
    new_owner_id,
)
from polytranslate.media.storage import MediaStorage
from polytranslate.telegram.auth import SessionInvalidError

# Built by concatenation so these test values never look like real credentials.
SESSION = "fake-" + "session-string"
SECRET_TEXT = "private-" + "message-body"
USER = 5
OWNER = "test-owner"
TOKEN = 7
CHAT_A = -1001111
CHAT_B = -1002222
CHAT_GROUP = -3333

CFG = ListenerConfig(
    lease_ttl_s=1.0,
    renew_every_s=0.02,
    backfill_limit=50,
    scan_every_s=0.05,
    retry=RetryPolicy(base_s=0.01, max_s=0.02, jitter=0.0),
)


def msg(chat_id: int, message_id: int, text: str | None = "hello") -> IncomingMessage:
    return IncomingMessage(
        chat_id=chat_id, message_id=message_id, date=datetime.now(UTC), text=text
    )


def source(user_source_id: int, chat_id: int, cursor: int = 0) -> SourceRef:
    kind = ChatKind.GROUP if chat_id == CHAT_GROUP else ChatKind.CHANNEL
    return SourceRef(
        user_source_id=user_source_id,
        tg_chat_id=chat_id,
        kind=kind,
        access_hash=None,
        last_message_id=cursor,
    )


# --------------------------------------------------------------------------- fakes
@dataclass
class FakeStore:
    sources: list[SourceRef] = field(default_factory=list)
    session: str | None = SESSION
    lease_free: bool = True
    lease_valid: bool = True
    renew_errors: int = 0
    sources_errors: int = 0
    record_error: Exception | None = None
    candidate_ids: list[int] = field(default_factory=list)
    candidates_error: Exception | None = None
    acquired: list[tuple[int, str]] = field(default_factory=list)
    released: list[tuple[int, str, int]] = field(default_factory=list)
    invalid: list[int] = field(default_factory=list)
    records: list[tuple[str, int | None, tuple[int, ...]]] = field(default_factory=list)
    media_jobs: list[MediaJob] = field(default_factory=list)
    stored: list[tuple[int, str, int]] = field(default_factory=list)
    failed: list[tuple[int, str, MediaStatus | None]] = field(default_factory=list)
    stored_accepted: bool = True

    async def acquire(self, user_id: int, owner: str, ttl_s: float) -> int | None:
        if not self.lease_free:
            return None
        self.acquired.append((user_id, owner))
        return TOKEN

    async def renew(self, user_id: int, owner: str, token: int, ttl_s: float) -> bool:
        if self.renew_errors:
            self.renew_errors -= 1
            raise ConnectionError("store down")
        return self.lease_valid and token == TOKEN

    async def release(self, user_id: int, owner: str, token: int) -> None:
        self.released.append((user_id, owner, token))

    async def load_session(self, user_id: int) -> str | None:
        return self.session

    async def mark_invalid(self, user_id: int) -> None:
        self.invalid.append(user_id)

    async def active_sources(self, user_id: int) -> list[SourceRef]:
        if self.sources_errors:
            self.sources_errors -= 1
            raise ConnectionError("store down")
        return list(self.sources)

    def _maybe_fail(self) -> None:
        if self.record_error is not None:
            error, self.record_error = self.record_error, None
            raise error

    async def record_new(
        self, user_id: int, token: int, source_id: int, message: IncomingMessage
    ) -> IngestResult:
        self._maybe_fail()
        self.records.append(("new", source_id, (message.message_id,)))
        return IngestResult(IngestOutcome.STORED, message_id=message.message_id, version=1)

    async def record_edit(
        self, user_id: int, token: int, source_id: int, message: IncomingMessage
    ) -> IngestResult:
        self._maybe_fail()
        self.records.append(("edit", source_id, (message.message_id,)))
        return IngestResult(IngestOutcome.STORED, message_id=message.message_id, version=2)

    async def record_delete(
        self, user_id: int, token: int, source_id: int | None, message_ids: Sequence[int]
    ) -> int:
        self._maybe_fail()
        self.records.append(("delete", source_id, tuple(message_ids)))
        return len(message_ids)

    async def candidates(self, shard_index: int, shard_count: int) -> list[int]:
        if self.candidates_error is not None:
            raise self.candidates_error
        return [uid for uid in self.candidate_ids if uid % shard_count == shard_index]

    # --- media (Phase 8) ---
    async def pending_media(self, user_id: int, limit: int) -> list[MediaJob]:
        return list(self.media_jobs[:limit])

    async def media_stored(
        self, user_id: int, token: int, media_id: int, *, path: str, size_bytes: int, ttl_s: int
    ) -> bool:
        self.media_jobs = [j for j in self.media_jobs if j.media_id != media_id]
        self.stored.append((media_id, path, size_bytes))
        return self.stored_accepted

    async def media_failed(
        self, user_id: int, token: int, media_id: int, code: str, *, status: MediaStatus | None
    ) -> None:
        self.failed.append((media_id, code, status))
        if status is None:  # retried later, one attempt more
            self.media_jobs = [
                replace(j, attempts=j.attempts + 1) if j.media_id == media_id else j
                for j in self.media_jobs
            ]
        else:
            self.media_jobs = [j for j in self.media_jobs if j.media_id != media_id]


async def _chunks(parts: list[bytes]) -> AsyncIterator[bytes]:
    for part in parts:
        yield part


@dataclass
class FakeTelegram:
    history: dict[int, list[IncomingMessage]] = field(default_factory=dict)
    start_errors: list[Exception] = field(default_factory=list)
    clients: list[FakeClient] = field(default_factory=list)
    history_calls: list[int] = field(default_factory=list)
    # media files by (chat id, message id); a missing key means the message is gone
    media: dict[tuple[int, int], list[bytes]] = field(default_factory=dict)
    download_errors: list[Exception] = field(default_factory=list)
    downloads: list[tuple[int, int]] = field(default_factory=list)

    def factory(self, session: str) -> FakeClient:
        client = FakeClient(self, session)
        self.clients.append(client)
        return client


class FakeClient:
    def __init__(self, server: FakeTelegram, session: str) -> None:
        self.server = server
        self.session = session
        self.handler: EventHandler | None = None
        self.gone = asyncio.Event()
        self.stopped = False

    async def start(self, on_event: EventHandler) -> None:
        if self.server.start_errors:
            raise self.server.start_errors.pop(0)
        self.handler = on_event

    async def history(self, source: SourceRef, *, limit: int) -> Sequence[IncomingMessage]:
        self.server.history_calls.append(source.user_source_id)
        missed = self.server.history.get(source.tg_chat_id, [])
        return [m for m in missed if m.message_id > source.last_message_id][:limit]

    async def download(self, source: SourceRef, message_id: int) -> AsyncIterator[bytes] | None:
        self.server.downloads.append((source.tg_chat_id, message_id))
        if self.server.download_errors:
            raise self.server.download_errors.pop(0)
        parts = self.server.media.get((source.tg_chat_id, message_id))
        return None if parts is None else _chunks(parts)

    async def wait_disconnected(self) -> None:
        await self.gone.wait()

    async def stop(self) -> None:
        self.stopped = True
        self.gone.set()

    async def push(self, event: ListenerEvent) -> None:
        assert self.handler is not None
        await self.handler(event)


async def eventually(check: Callable[[], bool], limit_s: float = 10.0) -> None:
    """Poll a condition on fake state that has no event of its own to wait on.

    ``limit_s`` is only a ceiling: a passing check returns at once. It is generous because a
    loaded machine (Docker running next to the suite) once missed a 2 s limit on a reconnect.
    """
    async with asyncio.timeout(limit_s):
        while not check():  # noqa: ASYNC110 - test helper polling plain attributes
            await asyncio.sleep(0.005)


def make_listener(
    store: FakeStore,
    server: FakeTelegram,
    config: ListenerConfig = CFG,
    storage: MediaStorage | None = None,
) -> UserListener:
    return UserListener(
        USER,
        store=store,
        client_factory=server.factory,
        owner=OWNER,
        config=config,
        storage=storage,
    )


async def connected(listener: UserListener, server: FakeTelegram, times: int = 1) -> FakeClient:
    await eventually(lambda: listener.connects >= times and server.clients[-1].handler is not None)
    return server.clients[-1]


# --------------------------------------------------------------------------- config
@pytest.mark.parametrize(
    "kwargs",
    [
        {"lease_ttl_s": 10.0, "renew_every_s": 10.0},
        {"lease_ttl_s": 10.0, "renew_every_s": 0.0},
        {"backfill_limit": -1},
    ],
)
def test_listener_config_validation(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError, match=r"renew_every_s|backfill_limit"):
        ListenerConfig(**kwargs)  # type: ignore[arg-type]


def test_owner_id_is_unique_per_call() -> None:
    assert new_owner_id() != new_owner_id()


# --------------------------------------------------------------------------- exits
async def test_lease_held_elsewhere_does_not_connect() -> None:
    store = FakeStore(sources=[source(1, CHAT_A)], lease_free=False)
    server = FakeTelegram()
    assert await make_listener(store, server).run() is ListenerExit.LEASE_HELD
    assert server.clients == []
    assert store.released == []


async def test_no_session_releases_lease() -> None:
    store = FakeStore(sources=[source(1, CHAT_A)], session=None)
    server = FakeTelegram()
    assert await make_listener(store, server).run() is ListenerExit.NO_SESSION
    assert server.clients == []
    assert store.released == [(USER, OWNER, TOKEN)]


async def test_no_sources_stops_and_disconnects() -> None:
    store = FakeStore(sources=[])
    server = FakeTelegram()
    assert await make_listener(store, server).run() is ListenerExit.NO_SOURCES
    assert all(client.stopped for client in server.clients)
    assert store.released == [(USER, OWNER, TOKEN)]


async def test_invalid_session_is_marked_fr009() -> None:
    store = FakeStore(sources=[source(1, CHAT_A)])
    server = FakeTelegram(start_errors=[SessionInvalidError("revoked")])
    assert await make_listener(store, server).run() is ListenerExit.SESSION_INVALID
    assert store.invalid == [USER]
    assert server.clients[0].stopped
    assert store.released == [(USER, OWNER, TOKEN)]


# --------------------------------------------------------------------------- events
async def test_live_events_are_processed_in_order() -> None:
    store = FakeStore(sources=[source(1, CHAT_A), source(3, CHAT_GROUP)])
    server = FakeTelegram()
    listener = make_listener(store, server)
    task = asyncio.create_task(listener.run())
    client = await connected(listener, server)

    await client.push(ListenerEvent.new(msg(CHAT_A, 11, SECRET_TEXT)))
    await client.push(ListenerEvent.new(msg(CHAT_B, 99)))  # not an enabled source
    await client.push(ListenerEvent.edited(msg(CHAT_A, 11, "changed")))
    await client.push(ListenerEvent.deleted(CHAT_A, [11, 12]))
    await client.push(ListenerEvent.deleted(CHAT_B, [5]))  # not an enabled source
    await client.push(ListenerEvent.deleted(None, [40]))  # basic group: chat unknown
    await eventually(lambda: len(store.records) == 4)

    store.lease_valid = False
    assert await task is ListenerExit.LEASE_LOST
    assert store.records == [
        ("new", 1, (11,)),
        ("edit", 1, (11,)),
        ("delete", 1, (11, 12)),
        ("delete", None, (40,)),
    ]
    assert client.stopped
    assert store.released == [(USER, OWNER, TOKEN)]


async def test_backfill_starts_at_cursor_and_skips_new_sources() -> None:
    store = FakeStore(sources=[source(1, CHAT_A, cursor=10), source(2, CHAT_B, cursor=0)])
    server = FakeTelegram(
        history={
            CHAT_A: [msg(CHAT_A, 9), msg(CHAT_A, 11), msg(CHAT_A, 12)],
            CHAT_B: [msg(CHAT_B, 1)],
        }
    )
    listener = make_listener(store, server)
    task = asyncio.create_task(listener.run())
    await connected(listener, server)
    store.lease_valid = False
    assert await task is ListenerExit.LEASE_LOST
    assert server.history_calls == [1]  # a source with no cursor imports no history
    assert store.records == [("new", 1, (11,)), ("new", 1, (12,))]


async def test_backfill_can_be_disabled() -> None:
    store = FakeStore(sources=[source(1, CHAT_A, cursor=10)])
    server = FakeTelegram(history={CHAT_A: [msg(CHAT_A, 11)]})
    config = ListenerConfig(lease_ttl_s=1.0, renew_every_s=0.02, backfill_limit=0, retry=CFG.retry)
    listener = make_listener(store, server, config)
    task = asyncio.create_task(listener.run())
    await connected(listener, server)
    store.lease_valid = False
    assert await task is ListenerExit.LEASE_LOST
    assert server.history_calls == []
    assert store.records == []


async def test_message_text_is_never_logged() -> None:
    store = FakeStore(sources=[source(1, CHAT_A)])
    server = FakeTelegram()
    listener = make_listener(store, server)
    with capture_logs() as logs:
        task = asyncio.create_task(listener.run())
        client = await connected(listener, server)
        await client.push(ListenerEvent.new(msg(CHAT_A, 11, SECRET_TEXT)))
        store.record_error = RuntimeError("db down")
        await client.push(ListenerEvent.edited(msg(CHAT_A, 11, SECRET_TEXT + "!")))
        await connected(listener, server, times=2)
        store.lease_valid = False
        await task
    assert logs
    assert SECRET_TEXT not in repr(logs)


# --------------------------------------------------------------------------- failures
async def test_connection_loss_reconnects_and_keeps_lease() -> None:
    store = FakeStore(sources=[source(1, CHAT_A, cursor=10)])
    server = FakeTelegram(history={CHAT_A: [msg(CHAT_A, 11)]})
    listener = make_listener(store, server)
    task = asyncio.create_task(listener.run())
    first = await connected(listener, server)

    first.gone.set()  # Telegram dropped the connection
    second = await connected(listener, server, times=2)
    assert second is not first
    assert first.stopped

    store.lease_valid = False
    assert await task is ListenerExit.LEASE_LOST
    assert store.acquired == [(USER, OWNER)]  # one lease for the whole time
    assert server.history_calls == [1, 1]  # every reconnect catches up again


async def test_failed_connect_is_retried() -> None:
    store = FakeStore(sources=[source(1, CHAT_A)])
    server = FakeTelegram(
        start_errors=[ListenerConnectionError(), ListenerConnectionError("flood wait")]
    )
    listener = make_listener(store, server)
    task = asyncio.create_task(listener.run())
    await connected(listener, server)
    store.lease_valid = False
    assert await task is ListenerExit.LEASE_LOST
    assert len(server.clients) == 3
    assert all(client.stopped for client in server.clients)


async def test_lease_lost_while_waiting_to_reconnect() -> None:
    store = FakeStore(sources=[source(1, CHAT_A)], lease_valid=False)
    server = FakeTelegram(start_errors=[ListenerConnectionError()])
    assert await make_listener(store, server).run() is ListenerExit.LEASE_LOST
    assert len(server.clients) == 1


async def test_store_error_while_recording_reconnects() -> None:
    store = FakeStore(sources=[source(1, CHAT_A)])
    server = FakeTelegram()
    listener = make_listener(store, server)
    task = asyncio.create_task(listener.run())
    client = await connected(listener, server)

    store.record_error = RuntimeError("db down")
    await client.push(ListenerEvent.new(msg(CHAT_A, 11)))
    await connected(listener, server, times=2)

    store.lease_valid = False
    assert await task is ListenerExit.LEASE_LOST
    assert store.records == []  # the backfill re-reads it after the cursor


async def test_fenced_write_stops_listener_at_once() -> None:
    store = FakeStore(sources=[source(1, CHAT_A)])
    server = FakeTelegram()
    listener = make_listener(store, server)
    task = asyncio.create_task(listener.run())
    client = await connected(listener, server)

    store.record_error = LeaseLostError("taken over")
    await client.push(ListenerEvent.new(msg(CHAT_A, 11)))
    assert await task is ListenerExit.LEASE_LOST
    assert listener.connects == 1  # no reconnect with a lost lease


async def test_all_sources_removed_while_running() -> None:
    store = FakeStore(sources=[source(1, CHAT_A)])
    server = FakeTelegram()
    listener = make_listener(store, server)
    task = asyncio.create_task(listener.run())
    await connected(listener, server)
    store.sources = []
    assert await task is ListenerExit.NO_SOURCES


async def test_new_source_is_picked_up_while_running() -> None:
    store = FakeStore(sources=[source(1, CHAT_A)])
    server = FakeTelegram()
    listener = make_listener(store, server)
    task = asyncio.create_task(listener.run())
    client = await connected(listener, server)

    store.sources = [source(1, CHAT_A), source(2, CHAT_B)]
    await asyncio.sleep(CFG.renew_every_s * 5)
    await client.push(ListenerEvent.new(msg(CHAT_B, 3)))
    await eventually(lambda: len(store.records) == 1)
    store.lease_valid = False
    await task
    assert store.records == [("new", 2, (3,))]


async def test_brief_store_outage_is_tolerated() -> None:
    store = FakeStore(sources=[source(1, CHAT_A)], renew_errors=2, sources_errors=0)
    server = FakeTelegram()
    listener = make_listener(store, server)
    task = asyncio.create_task(listener.run())
    client = await connected(listener, server)
    store.sources_errors = 2  # refreshing the sources fails for a moment

    await asyncio.sleep(CFG.renew_every_s * 6)
    assert not task.done()
    await client.push(ListenerEvent.new(msg(CHAT_A, 11)))
    await eventually(lambda: len(store.records) == 1)
    assert listener.connects == 1

    store.lease_valid = False
    assert await task is ListenerExit.LEASE_LOST


# --------------------------------------------------------------------------- supervisor
class StubListener(UserListener):
    def __init__(self, user_id: int, started: list[int], fail: bool = False) -> None:
        super().__init__(
            user_id, store=FakeStore(), client_factory=FakeTelegram().factory, owner=OWNER
        )
        self.started = started
        self.fail = fail
        self.gate = asyncio.Event()

    async def run(self) -> ListenerExit:
        self.started.append(self.user_id)
        if self.fail:
            raise RuntimeError("boom")
        await self.gate.wait()
        return ListenerExit.STOPPED


def test_shard_validation() -> None:
    store = FakeStore()
    with pytest.raises(ValueError, match="shard_index"):
        ShardSupervisor(store, lambda uid: StubListener(uid, []), shard_index=2, shard_count=2)


async def test_supervisor_starts_one_listener_per_user_of_its_shard() -> None:
    store = FakeStore(candidate_ids=[1, 2, 3, 4])
    started: list[int] = []
    listeners: dict[int, StubListener] = {}

    def factory(user_id: int) -> StubListener:
        listeners[user_id] = StubListener(user_id, started)
        return listeners[user_id]

    supervisor = ShardSupervisor(store, factory, shard_index=1, shard_count=2, config=CFG)
    await supervisor.scan()
    await supervisor.scan()  # no duplicates while running
    await eventually(lambda: len(started) == 2)
    assert sorted(supervisor.tasks) == [1, 3]

    listeners[1].gate.set()  # user 1's listener ended: restarted on the next scan
    await eventually(supervisor.tasks[1].done)
    await supervisor.scan()
    await eventually(lambda: len(started) == 3)
    assert sorted(started) == [1, 1, 3]

    await supervisor.shutdown()
    assert supervisor.tasks == {}


async def test_supervisor_logs_crash_and_survives_scan_errors() -> None:
    store = FakeStore(candidate_ids=[1])
    started: list[int] = []
    supervisor = ShardSupervisor(store, lambda uid: StubListener(uid, started, fail=True))
    with capture_logs() as logs:
        await supervisor.scan()
        await eventually(supervisor.tasks[1].done)
        store.candidates_error = ConnectionError("store down")
        await supervisor.scan()
    events = [entry["event"] for entry in logs]
    assert "listener_crashed" in events
    assert "shard_scan_failed" in events
    assert supervisor.tasks == {}


async def test_supervisor_run_stops_on_event() -> None:
    store = FakeStore(candidate_ids=[1])
    started: list[int] = []
    supervisor = ShardSupervisor(store, lambda uid: StubListener(uid, started), config=CFG)
    stop = asyncio.Event()
    runner = asyncio.create_task(supervisor.run(stop))
    await eventually(lambda: started == [1])
    stop.set()
    await asyncio.wait_for(runner, 1.0)
    assert supervisor.tasks == {}


# --------------------------------------------------------------------------- media (Phase 8)
JOB = MediaJob(media_id=21, user_source_id=1, tg_message_id=11)


def files_in(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()]


async def run_media(
    store: FakeStore,
    server: FakeTelegram,
    storage: MediaStorage,
    done: Callable[[], bool],
    config: ListenerConfig = CFG,
) -> UserListener:
    listener = make_listener(store, server, config, storage)
    task = asyncio.create_task(listener.run())
    await eventually(done)
    store.lease_valid = False
    assert await task is ListenerExit.LEASE_LOST
    return listener


async def test_media_is_downloaded_to_the_volume(tmp_path: Path) -> None:
    store = FakeStore(sources=[source(1, CHAT_A)], media_jobs=[JOB])
    server = FakeTelegram(media={(CHAT_A, 11): [b"abc", b"def"]})
    await run_media(store, server, MediaStorage(tmp_path), lambda: bool(store.stored))
    assert store.stored == [(21, f"{USER}/21", 6)]
    assert (tmp_path / str(USER) / "21").read_bytes() == b"abcdef"
    assert store.failed == []


async def test_media_of_a_deleted_message_is_given_up(tmp_path: Path) -> None:
    store = FakeStore(sources=[source(1, CHAT_A)], media_jobs=[JOB])
    server = FakeTelegram()  # no file: the message is gone
    await run_media(store, server, MediaStorage(tmp_path), lambda: bool(store.failed))
    assert store.failed == [(21, MediaFailure.SOURCE_GONE, MediaStatus.FAILED)]


async def test_media_of_an_inactive_source_is_given_up(tmp_path: Path) -> None:
    store = FakeStore(
        sources=[source(1, CHAT_A)], media_jobs=[MediaJob(21, user_source_id=9, tg_message_id=11)]
    )
    server = FakeTelegram()
    await run_media(store, server, MediaStorage(tmp_path), lambda: bool(store.failed))
    assert store.failed == [(21, MediaFailure.SOURCE_INACTIVE, MediaStatus.FAILED)]
    assert server.downloads == []


async def test_media_over_the_limit_is_skipped(tmp_path: Path) -> None:
    store = FakeStore(sources=[source(1, CHAT_A)], media_jobs=[JOB])
    server = FakeTelegram(media={(CHAT_A, 11): [b"abc", b"def"]})
    config = replace(CFG, media_max_bytes=4)
    await run_media(store, server, MediaStorage(tmp_path), lambda: bool(store.failed), config)
    assert store.failed == [(21, MediaSkip.TOO_LARGE, MediaStatus.SKIPPED)]
    assert files_in(tmp_path) == []


async def test_failed_download_is_retried_then_given_up(tmp_path: Path) -> None:
    store = FakeStore(sources=[source(1, CHAT_A)], media_jobs=[JOB])
    server = FakeTelegram(
        media={(CHAT_A, 11): [b"x"]},
        download_errors=[ListenerConnectionError(), ListenerConnectionError()],
    )
    config = replace(CFG, media_attempts=2)
    listener = await run_media(
        store, server, MediaStorage(tmp_path), lambda: len(store.failed) == 2, config
    )
    assert store.failed == [
        (21, MediaFailure.DOWNLOAD_FAILED, None),  # retried after the reconnect
        (21, MediaFailure.DOWNLOAD_FAILED, MediaStatus.FAILED),  # attempts used up
    ]
    assert listener.connects >= 2
    assert store.stored == []


async def test_file_is_removed_when_the_row_moved_on(tmp_path: Path) -> None:
    store = FakeStore(sources=[source(1, CHAT_A)], media_jobs=[JOB], stored_accepted=False)
    server = FakeTelegram(media={(CHAT_A, 11): [b"abc"]})
    target = tmp_path / str(USER) / "21"
    # Wait for the removal before stopping: a stop cancels a removal that has not started yet
    # (the janitor's orphan sweep covers that case in production).
    await run_media(
        store,
        server,
        MediaStorage(tmp_path),
        lambda: bool(store.stored) and not target.exists(),
    )
    assert store.stored == [(21, f"{USER}/21", 3)]


async def test_without_storage_nothing_is_downloaded() -> None:
    store = FakeStore(sources=[source(1, CHAT_A)], media_jobs=[JOB])
    server = FakeTelegram(media={(CHAT_A, 11): [b"abc"]})
    listener = make_listener(store, server)
    task = asyncio.create_task(listener.run())
    client = await connected(listener, server)
    await client.push(ListenerEvent.new(msg(CHAT_A, 12)))
    await eventually(lambda: bool(store.records))
    store.lease_valid = False
    assert await task is ListenerExit.LEASE_LOST
    assert server.downloads == []
