"""One user's listener and the shard supervisor (FR-022..FR-027, ADR-0011).

* :class:`UserListener` holds the user's lease while it is connected. It backfills missed
  messages from the stored cursor, then processes live events one at a time, in arrival order.
  A lost connection is retried with backoff while the lease is kept. A lost lease stops the
  listener at once (fencing: the store refuses writes with an old token).
* :class:`ShardSupervisor` starts one :class:`UserListener` per eligible user of its shard.

Everything goes through :class:`ListenerStore` and :class:`ListenerClient`, so the rules are
tested with fakes; :mod:`polytranslate.listener.store` is the PostgreSQL implementation.
Message text is never logged.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import os
import secrets
import socket
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Final, Protocol

from polytranslate.core.logging import get_logger
from polytranslate.db.models import MediaStatus
from polytranslate.db.pipeline import IngestOutcome, IngestResult, LeaseLostError
from polytranslate.domain.media import BOT_UPLOAD_MAX_BYTES, MediaFailure, MediaJob, MediaSkip
from polytranslate.jobs.retry import RetryPolicy
from polytranslate.listener.events import (
    EventKind,
    IncomingMessage,
    ListenerClient,
    ListenerClientFactory,
    ListenerConnectionError,
    ListenerEvent,
    SourceRef,
)
from polytranslate.media.storage import MediaStorage, MediaTooLargeError
from polytranslate.telegram.auth import SessionInvalidError

log = get_logger("polytranslate.listener")


class ListenerExit(enum.StrEnum):
    LEASE_HELD = "lease_held"  # another process serves this user
    LEASE_LOST = "lease_lost"
    NO_SESSION = "no_session"
    NO_SOURCES = "no_sources"
    SESSION_INVALID = "session_invalid"  # FR-009: the user must log in again
    STOPPED = "stopped"


_RECONNECT_RETRY: Final = RetryPolicy(base_s=2.0, max_s=300.0)


@dataclass(frozen=True, slots=True)
class ListenerConfig:
    lease_ttl_s: float = 30.0
    renew_every_s: float = 10.0
    backfill_limit: int = 200
    scan_every_s: float = 15.0
    retry: RetryPolicy = _RECONNECT_RETRY  # frozen, so sharing one instance is safe
    # --- media download (Phase 8, FR-036, DEC-04) ---
    media_max_bytes: int = BOT_UPLOAD_MAX_BYTES
    media_ttl_s: int = 24 * 3600
    media_attempts: int = 3  # downloads tried before the item is given up (FR-038)
    media_batch: int = 20
    media_poll_s: float = 15.0  # safety poll; a stored media message wakes the fetcher at once

    def __post_init__(self) -> None:
        if not 0 < self.renew_every_s < self.lease_ttl_s:
            raise ValueError("need 0 < renew_every_s < lease_ttl_s")
        if self.backfill_limit < 0:
            raise ValueError("backfill_limit must be >= 0")
        if self.media_max_bytes < 1 or self.media_ttl_s < 1 or self.media_attempts < 1:
            raise ValueError("media limits must be positive")
        if self.media_batch < 1 or self.media_poll_s <= 0:
            raise ValueError("media_batch and media_poll_s must be positive")


class ListenerStore(Protocol):
    async def acquire(self, user_id: int, owner: str, ttl_s: float) -> int | None: ...
    async def renew(self, user_id: int, owner: str, token: int, ttl_s: float) -> bool: ...
    async def release(self, user_id: int, owner: str, token: int) -> None: ...
    async def load_session(self, user_id: int) -> str | None: ...
    async def mark_invalid(self, user_id: int) -> None: ...
    async def active_sources(self, user_id: int) -> list[SourceRef]: ...
    async def record_new(
        self, user_id: int, token: int, source_id: int, message: IncomingMessage
    ) -> IngestResult: ...
    async def record_edit(
        self, user_id: int, token: int, source_id: int, message: IncomingMessage
    ) -> IngestResult: ...
    async def record_delete(
        self, user_id: int, token: int, source_id: int | None, message_ids: Sequence[int]
    ) -> int: ...
    async def candidates(self, shard_index: int, shard_count: int) -> list[int]: ...
    # --- media (Phase 8) ---
    async def pending_media(self, user_id: int, limit: int) -> list[MediaJob]: ...
    async def media_stored(
        self, user_id: int, token: int, media_id: int, *, path: str, size_bytes: int, ttl_s: int
    ) -> bool: ...
    async def media_failed(
        self, user_id: int, token: int, media_id: int, code: str, *, status: MediaStatus | None
    ) -> None: ...


def new_owner_id() -> str:
    """Unique per process start: host, pid and a random suffix (no user data)."""
    return f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(4)}"


class _Stop(Exception):  # noqa: N818 - internal control flow, never escapes
    def __init__(self, reason: ListenerExit) -> None:
        super().__init__(reason.value)
        self.reason = reason


class UserListener:
    def __init__(
        self,
        user_id: int,
        *,
        store: ListenerStore,
        client_factory: ListenerClientFactory,
        owner: str,
        config: ListenerConfig | None = None,
        sleep: Callable[[float], Awaitable[object]] | None = None,
        storage: MediaStorage | None = None,  # None: media is not downloaded (tests, tools)
    ) -> None:
        self.user_id = user_id
        self._store = store
        self._client_factory = client_factory
        self._owner = owner
        self._config = config or ListenerConfig()
        self._sleep = sleep or asyncio.sleep
        self._storage = storage
        self._media_wakeup = asyncio.Event()
        self._sources: dict[int, SourceRef] = {}  # by Telegram chat id
        self._by_source_id: dict[int, SourceRef] = {}
        self._attempt = 0
        self._last_renew = 0.0
        self.connects = 0  # for tests and metrics

    # ------------------------------------------------------------------ lifecycle
    async def run(self) -> ListenerExit:
        cfg = self._config
        token = await self._store.acquire(self.user_id, self._owner, cfg.lease_ttl_s)
        if token is None:
            return ListenerExit.LEASE_HELD
        self._last_renew = time.monotonic()
        log.info("listener_started", user_id=self.user_id, lease_token=token)
        try:
            reason = await self._run_with_lease(token)
        finally:
            with contextlib.suppress(Exception):
                await self._store.release(self.user_id, self._owner, token)
        log.info("listener_stopped", user_id=self.user_id, reason=reason.value)
        return reason

    async def _run_with_lease(self, token: int) -> ListenerExit:
        while True:
            session = await self._store.load_session(self.user_id)
            if session is None:
                return ListenerExit.NO_SESSION
            client = self._client_factory(session)
            try:
                await self._serve(client, token)
            except _Stop as stop:
                return stop.reason
            except LeaseLostError:
                return ListenerExit.LEASE_LOST
            except SessionInvalidError:
                await self._store.mark_invalid(self.user_id)
                return ListenerExit.SESSION_INVALID
            except ListenerConnectionError as exc:
                self._attempt += 1
                delay = max(float(exc.retry_after_s), self._config.retry.delay(self._attempt))
                log.warning(
                    "listener_disconnected",
                    user_id=self.user_id,
                    attempt=self._attempt,
                    retry_in_s=round(delay, 1),
                )
            finally:
                with contextlib.suppress(Exception):
                    await client.stop()
            if not await self._wait_keeping_lease(token, delay):
                return ListenerExit.LEASE_LOST

    async def _wait_keeping_lease(self, token: int, delay: float) -> bool:
        """Sleep ``delay`` seconds but keep renewing, so no other process takes the user."""
        deadline = time.monotonic() + delay
        while (remaining := deadline - time.monotonic()) > 0:
            await self._sleep(min(remaining, self._config.renew_every_s))
            if not await self._renew(token):
                return False
        return True

    async def _renew(self, token: int) -> bool:
        """True while the lease is ours. A store outage is tolerated until the lease expires."""
        try:
            ok = await self._store.renew(self.user_id, self._owner, token, self._config.lease_ttl_s)
        except Exception:  # noqa: BLE001 - e.g. PostgreSQL briefly unreachable
            log.warning("lease_renew_failed", user_id=self.user_id)
            return time.monotonic() - self._last_renew < self._config.lease_ttl_s
        if ok:
            self._last_renew = time.monotonic()
        return ok

    # ------------------------------------------------------------------ connected
    async def _serve(self, client: ListenerClient, token: int) -> None:
        await self._refresh_sources()
        queue: asyncio.Queue[ListenerEvent] = asyncio.Queue()

        async def enqueue(event: ListenerEvent) -> None:
            queue.put_nowait(event)

        # Live events are queued while the backfill runs; duplicates are dropped by the store.
        await client.start(enqueue)
        self.connects += 1
        await self._backfill(client, token)
        self._attempt = 0
        log.info("listener_connected", user_id=self.user_id, sources=len(self._sources))

        tasks = [
            asyncio.create_task(self._consume(queue, token), name="consume"),
            asyncio.create_task(self._keep_lease(token), name="lease"),
            asyncio.create_task(self._until_disconnected(client), name="connection"),
        ]
        if self._storage is not None:
            tasks.append(asyncio.create_task(self._fetch_media(client, token), name="media"))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
            for task in done:
                task.result()  # re-raises the reason this connection ended
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _until_disconnected(self, client: ListenerClient) -> None:
        await client.wait_disconnected()
        raise ListenerConnectionError()

    async def _keep_lease(self, token: int) -> None:
        while True:
            await self._sleep(self._config.renew_every_s)
            if not await self._renew(token):
                raise LeaseLostError("listener lease lost")
            try:
                await self._refresh_sources()  # picks up sources added, paused or removed
            except _Stop:
                raise  # every source was paused or removed: free the connection
            except Exception:  # noqa: BLE001 - store briefly unavailable: keep the old list
                log.warning("listener_sources_refresh_failed", user_id=self.user_id)

    async def _refresh_sources(self) -> None:
        sources = await self._store.active_sources(self.user_id)
        if not sources:
            raise _Stop(ListenerExit.NO_SOURCES)
        self._sources = {source.tg_chat_id: source for source in sources}
        self._by_source_id = {source.user_source_id: source for source in sources}

    async def _backfill(self, client: ListenerClient, token: int) -> None:
        """Catch up after a restart or reconnect, starting at each source's stored cursor.

        A source that has never seen a message (cursor 0) is not backfilled: enabling a source
        must not import its whole history.
        """
        limit = self._config.backfill_limit
        if limit == 0:
            return
        for source in list(self._sources.values()):
            if source.last_message_id <= 0:
                continue
            missed = await client.history(source, limit=limit)
            for message in missed:
                result = await self._store.record_new(
                    self.user_id, token, source.user_source_id, message
                )
                self._wake_fetcher(message, result)
            if missed:
                log.info(
                    "listener_backfill", user_id=self.user_id, source=source.user_source_id,
                    messages=len(missed),
                )  # fmt: skip

    async def _consume(self, queue: asyncio.Queue[ListenerEvent], token: int) -> None:
        while True:
            event = await queue.get()
            try:
                await self._handle(event, token)
            except (LeaseLostError, _Stop):
                raise
            except Exception:
                # The store is unavailable. Reconnect: the backfill re-reads missed messages
                # because the cursor only moves inside the same transaction as the message.
                log.exception("listener_event_failed", user_id=self.user_id, kind=event.kind)
                raise ListenerConnectionError("store unavailable") from None

    async def _handle(self, event: ListenerEvent, token: int) -> None:
        if event.kind is EventKind.DELETED:
            if event.chat_id is None:
                await self._store.record_delete(self.user_id, token, None, event.message_ids)
                return
            source = self._sources.get(event.chat_id)
            if source is not None:
                await self._store.record_delete(
                    self.user_id, token, source.user_source_id, event.message_ids
                )
            return
        message = event.message
        if message is None:
            return
        source = self._sources.get(message.chat_id)
        if source is None:
            return  # a chat the user has not enabled as a source
        if event.kind is EventKind.NEW:
            result = await self._store.record_new(
                self.user_id, token, source.user_source_id, message
            )
        else:
            result = await self._store.record_edit(
                self.user_id, token, source.user_source_id, message
            )
        self._wake_fetcher(message, result)
        log.debug(
            "listener_event", user_id=self.user_id, kind=event.kind.value,
            outcome=result.outcome.value,
        )  # fmt: skip

    # ------------------------------------------------------------------ media (Phase 8)
    def _wake_fetcher(self, message: IncomingMessage, result: IngestResult) -> None:
        if message.media is not None and result.outcome is IngestOutcome.STORED:
            self._media_wakeup.set()

    async def _fetch_media(self, client: ListenerClient, token: int) -> None:
        """Download allowed media to the shared volume, one file at a time (FR-036, DEC-04).

        Runs beside the event consumer, so a large file never delays new messages. A store
        outage is waited out; connection trouble ends the connection like everywhere else.
        """
        cfg = self._config
        while True:
            self._media_wakeup.clear()
            try:
                jobs = await self._store.pending_media(self.user_id, cfg.media_batch)
                for job in jobs:
                    await self._fetch_one(client, token, job)
            except (LeaseLostError, ListenerConnectionError, SessionInvalidError, _Stop):
                raise
            except Exception:  # noqa: BLE001 - store briefly unavailable: try again later
                log.warning("media_fetch_failed", user_id=self.user_id)
                jobs = []
            if len(jobs) < cfg.media_batch:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._media_wakeup.wait(), cfg.media_poll_s)

    async def _fetch_one(self, client: ListenerClient, token: int, job: MediaJob) -> None:
        storage = self._storage
        assert storage is not None  # noqa: S101 - the task only runs with storage
        cfg = self._config
        last_try = job.attempts + 1 >= cfg.media_attempts
        retry_or_fail = MediaStatus.FAILED if last_try else None

        async def fail(code: str, status: MediaStatus | None) -> None:
            await self._store.media_failed(self.user_id, token, job.media_id, code, status=status)
            log.info(
                "media_not_stored", user_id=self.user_id, media_id=job.media_id, reason=code,
                final=status is not None,
            )  # fmt: skip

        source = self._by_source_id.get(job.user_source_id)
        if source is None:
            await fail(MediaFailure.SOURCE_INACTIVE, MediaStatus.FAILED)
            return
        relative = storage.relative_path(self.user_id, job.media_id)
        try:
            chunks = await client.download(source, job.tg_message_id)
            if chunks is None:
                await fail(MediaFailure.SOURCE_GONE, MediaStatus.FAILED)
                return
            size = await storage.write(relative, chunks, max_bytes=cfg.media_max_bytes)
        except MediaTooLargeError:
            await fail(MediaSkip.TOO_LARGE, MediaStatus.SKIPPED)  # Telegram did not say the size
            return
        except ListenerConnectionError:
            await fail(MediaFailure.DOWNLOAD_FAILED, retry_or_fail)
            raise  # reconnect with backoff; a flood wait is honoured there
        except OSError:
            await fail(MediaFailure.STORAGE_ERROR, retry_or_fail)
            return
        if not await self._store.media_stored(
            self.user_id, token, job.media_id, path=relative, size_bytes=size,
            ttl_s=cfg.media_ttl_s,
        ):  # fmt: skip
            with contextlib.suppress(OSError):
                await storage.remove(relative)  # the row moved on meanwhile (expired)
            return
        log.info("media_stored", user_id=self.user_id, media_id=job.media_id, size_bytes=size)


class ShardSupervisor:
    """Runs a :class:`UserListener` for every eligible user with ``id % count == index``."""

    def __init__(
        self,
        store: ListenerStore,
        make_listener: Callable[[int], UserListener],
        *,
        shard_index: int = 0,
        shard_count: int = 1,
        config: ListenerConfig | None = None,
    ) -> None:
        if not 0 <= shard_index < shard_count:
            raise ValueError("need 0 <= shard_index < shard_count")
        self._store = store
        self._make_listener = make_listener
        self._shard = (shard_index, shard_count)
        self._config = config or ListenerConfig()
        self.tasks: dict[int, asyncio.Task[ListenerExit]] = {}

    async def run(self, stop: asyncio.Event) -> None:
        log.info("shard_started", shard_index=self._shard[0], shard_count=self._shard[1])
        try:
            while not stop.is_set():
                await self.scan()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), self._config.scan_every_s)
        finally:
            await self.shutdown()

    async def scan(self) -> None:
        for user_id, task in list(self.tasks.items()):
            if task.done():
                del self.tasks[user_id]
                if not task.cancelled() and task.exception() is not None:
                    log.error(
                        "listener_crashed", user_id=user_id,
                        error=type(task.exception()).__name__,
                    )  # fmt: skip
        try:
            user_ids = await self._store.candidates(*self._shard)
        except Exception:  # noqa: BLE001 - try again on the next scan
            log.warning("shard_scan_failed")
            return
        for user_id in user_ids:
            if user_id not in self.tasks:
                listener = self._make_listener(user_id)
                self.tasks[user_id] = asyncio.create_task(
                    listener.run(), name=f"listener-{user_id}"
                )

    async def shutdown(self) -> None:
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)
        self.tasks.clear()
