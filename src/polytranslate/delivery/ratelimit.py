"""Bot API send limits (NFR-010, NFR-020).

Telegram allows a bot about 20 messages per minute in one group and about 30 per second in
total. :class:`SendLimiter` keeps every send under configurable, slightly lower limits, and a
``retry_after`` from Telegram (flood control) blocks that chat until it has passed. Limits are
never worked around: when the wait would be long, the job is retried later instead of holding a
worker slot.

The limits are per process. Run one deliverer process per bot token, or lower the limits.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Final

from polytranslate.delivery import bot as api
from polytranslate.delivery.bot import DeliveryError

_CHAT_WINDOW_S: Final = 60.0
_GLOBAL_WINDOW_S: Final = 1.0
_PRUNE_ABOVE: Final = 10_000  # chats tracked before idle ones are forgotten


def _trim(window: deque[float], since: float) -> None:
    while window and window[0] <= since:
        window.popleft()


class SendLimiter:
    def __init__(
        self,
        *,
        per_chat_per_minute: int = 20,
        global_per_second: int = 25,
        max_wait_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if per_chat_per_minute < 1 or global_per_second < 1 or max_wait_s < 0:
            raise ValueError("limits must be >= 1 and max_wait_s >= 0")
        self._per_chat = per_chat_per_minute
        self._per_second = global_per_second
        self._max_wait_s = max_wait_s
        self._clock = clock
        self._sleep = sleep
        self._chats: dict[int, deque[float]] = {}
        self._global: deque[float] = deque()
        self._blocked_until: dict[int, float] = {}
        self._lock = asyncio.Lock()

    def penalize(self, chat_id: int, seconds: float) -> None:
        """Telegram asked us to wait (flood control): no send to this chat before then."""
        until = self._clock() + max(0.0, seconds)
        self._blocked_until[chat_id] = max(self._blocked_until.get(chat_id, 0.0), until)

    async def acquire(self, chat_id: int) -> None:
        """Wait for a send slot; raises a retryable ``flood_wait`` if that takes too long."""
        while True:
            async with self._lock:
                now = self._clock()
                wait = self._wait_s(chat_id, now)
                if wait <= 0:
                    self._record(chat_id, now)
                    return
            if wait > self._max_wait_s:
                raise DeliveryError(api.FLOOD, retryable=True, retry_after_s=wait)
            await self._sleep(wait)

    def _wait_s(self, chat_id: int, now: float) -> float:
        _trim(self._global, now - _GLOBAL_WINDOW_S)
        chat = self._chats.setdefault(chat_id, deque())
        _trim(chat, now - _CHAT_WINDOW_S)
        wait = self._blocked_until.get(chat_id, 0.0) - now
        if len(self._global) >= self._per_second:
            wait = max(wait, self._global[0] + _GLOBAL_WINDOW_S - now)
        if len(chat) >= self._per_chat:
            wait = max(wait, chat[0] + _CHAT_WINDOW_S - now)
        return wait

    def _record(self, chat_id: int, now: float) -> None:
        self._global.append(now)
        self._chats[chat_id].append(now)
        if self._blocked_until.get(chat_id, now + 1) <= now:
            del self._blocked_until[chat_id]
        if len(self._chats) > _PRUNE_ABOVE:
            since = now - _CHAT_WINDOW_S
            idle = [cid for cid, sent in self._chats.items() if not sent or sent[-1] <= since]
            for cid in idle:
                del self._chats[cid]
