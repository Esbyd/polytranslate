"""Receivers ride out broker outages instead of crashing the service (Phase 9)."""

from __future__ import annotations

import asyncio

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from polytranslate.jobs import receiver
from polytranslate.jobs.receiver import backoff_s, is_connection_error, listen_until_stopped


@pytest.fixture(autouse=True)
def no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(receiver, "BACKOFF_S", (0.0,))


def test_connection_errors_are_recognised_inside_groups() -> None:
    err = RedisConnectionError("closed")
    assert is_connection_error(err)
    assert is_connection_error(ExceptionGroup("tg", [err, OSError("dns")]))
    assert not is_connection_error(ExceptionGroup("tg", [err, ValueError("bug")]))
    assert not is_connection_error(ValueError("bug"))


def test_backoff_is_capped() -> None:
    assert backoff_s(0) == 0.0
    assert backoff_s(1) == receiver.BACKOFF_S[0]
    assert backoff_s(99) == receiver.BACKOFF_S[-1]


async def test_retries_connection_errors_until_the_broker_is_back() -> None:
    calls = 0

    async def listen(stop: asyncio.Event) -> None:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise ExceptionGroup("tg", [RedisConnectionError("Connection closed by server.")])

    await listen_until_stopped(listen, asyncio.Event(), service="test")
    assert calls == 3


async def test_other_errors_still_propagate() -> None:
    async def listen(stop: asyncio.Event) -> None:
        raise ValueError("a bug, not an outage")

    with pytest.raises(ValueError, match="a bug"):
        await listen_until_stopped(listen, asyncio.Event(), service="test")


async def test_stop_during_an_outage_ends_the_loop() -> None:
    stop = asyncio.Event()
    calls = 0

    async def listen(event: asyncio.Event) -> None:
        nonlocal calls
        calls += 1
        event.set()  # SIGTERM arrives while Redis is down
        raise RedisConnectionError("down")

    await listen_until_stopped(listen, stop, service="test")
    assert calls == 1
