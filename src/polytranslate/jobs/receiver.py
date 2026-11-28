"""Keep a Taskiq receiver alive across broker outages (Phase 9, resilience).

Taskiq's prefetcher does not reconnect: when Redis goes away, ``Receiver.listen`` raises a
``redis.ConnectionError`` (wrapped in an ``ExceptionGroup`` by anyio) and the whole service
exits. Docker would restart it, but a crash loop hides real failures and spams tracebacks.

:func:`listen_until_stopped` runs a fresh receiver, and on a *connection* error waits with a
capped backoff and starts again until ``stop`` is set. Any other error still propagates. No job
is lost while Redis is down: the outbox row stays in PostgreSQL and the relay requeues it
(ADR-0003).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from typing import Final

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from polytranslate.core.logging import get_logger

log = get_logger("polytranslate.jobs.receiver")

BACKOFF_S: Final = (1.0, 2.0, 5.0, 10.0, 30.0)
HEALTHY_RUN_S: Final = 60.0
_CONNECTION_ERRORS: Final = (RedisConnectionError, RedisTimeoutError, OSError)

Listen = Callable[[asyncio.Event], Awaitable[None]]


def is_connection_error(exc: BaseException) -> bool:
    """True for a broker connection error, or a group made only of them."""
    if isinstance(exc, BaseExceptionGroup):
        return all(is_connection_error(inner) for inner in exc.exceptions)
    return isinstance(exc, _CONNECTION_ERRORS)


def backoff_s(failures: int) -> float:
    return BACKOFF_S[min(failures, len(BACKOFF_S)) - 1] if failures > 0 else 0.0


async def listen_until_stopped(listen: Listen, stop: asyncio.Event, *, service: str) -> None:
    """Run ``listen(stop)`` until it returns or ``stop`` is set, riding out broker outages.

    ``listen`` must build a new receiver on every call: a receiver whose task group failed is
    not reused.
    """
    loop = asyncio.get_running_loop()
    failures = 0
    while not stop.is_set():
        started = loop.time()
        try:
            await listen(stop)
        except Exception as exc:
            if not is_connection_error(exc):
                raise
            if loop.time() - started >= HEALTHY_RUN_S:
                failures = 0  # it ran fine for a while: a new outage starts the backoff again
            failures += 1
            delay = backoff_s(failures)
            # The error type is enough: the message may carry the broker address.
            log.warning(
                "broker_unavailable",
                service=service,
                error_type=type(exc).__name__,
                failures=failures,
                retry_in_s=delay,
            )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=delay)
            continue
        if failures:
            log.info("broker_recovered", service=service, failures=failures)
        return
