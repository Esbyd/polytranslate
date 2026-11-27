"""Bot API send limits (NFR-010, NFR-020) with a fake clock."""

from __future__ import annotations

import asyncio

import pytest

from polytranslate.delivery import bot as api
from polytranslate.delivery.bot import DeliveryError
from polytranslate.delivery.ratelimit import SendLimiter


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def limiter(clock: FakeTime, **limits: float) -> SendLimiter:
    return SendLimiter(clock=clock, sleep=clock.sleep, **limits)  # type: ignore[arg-type]


async def test_sends_under_the_limits_do_not_wait() -> None:
    clock = FakeTime()
    limits = limiter(clock, per_chat_per_minute=3, global_per_second=10)
    for chat in (1, 1, 1, 2, 2):
        await limits.acquire(chat)
    assert clock.slept == []


async def test_per_chat_limit_waits_for_the_minute_window() -> None:
    clock = FakeTime()
    limits = limiter(clock, per_chat_per_minute=3, global_per_second=10, max_wait_s=120)
    for _ in range(3):
        await limits.acquire(1)
    await limits.acquire(2)  # another chat is not held up
    assert clock.slept == []
    await limits.acquire(1)
    assert clock.slept == [60.0]


async def test_global_limit_waits_across_chats() -> None:
    clock = FakeTime()
    limits = limiter(clock, per_chat_per_minute=20, global_per_second=2)
    await limits.acquire(1)
    await limits.acquire(2)
    await limits.acquire(3)
    assert clock.slept == [1.0]


async def test_flood_wait_blocks_only_that_chat() -> None:
    clock = FakeTime()
    limits = limiter(clock, max_wait_s=30)
    limits.penalize(1, 10)
    await limits.acquire(2)
    assert clock.slept == []
    await limits.acquire(1)
    assert clock.slept == [10.0]
    await limits.acquire(1)  # the block is over
    assert clock.slept == [10.0]


async def test_long_wait_becomes_a_retryable_flood_error() -> None:
    clock = FakeTime()
    limits = limiter(clock, max_wait_s=5)
    limits.penalize(1, 42)
    with pytest.raises(DeliveryError) as caught:
        await limits.acquire(1)
    assert caught.value.code == api.FLOOD
    assert caught.value.retryable
    assert caught.value.retry_after_s == pytest.approx(42)
    assert clock.slept == []  # no worker slot is held while waiting


async def test_a_shorter_penalty_never_shortens_a_longer_one() -> None:
    clock = FakeTime()
    limits = limiter(clock, max_wait_s=60)
    limits.penalize(1, 20)
    limits.penalize(1, 5)
    await limits.acquire(1)
    assert clock.slept == [20.0]


@pytest.mark.parametrize(
    "limits",
    [{"per_chat_per_minute": 0}, {"global_per_second": 0}, {"max_wait_s": -1}],
)
def test_invalid_limits_are_rejected(limits: dict[str, float]) -> None:
    with pytest.raises(ValueError, match="limits"):
        SendLimiter(**limits)  # type: ignore[arg-type]


class SharedTime(FakeTime):
    """Concurrent sleepers share one clock: time moves to the latest wake-up, not their sum."""

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        target = self.now + seconds
        await asyncio.sleep(0)
        self.now = max(self.now, target)


async def test_concurrent_workers_in_one_process_share_the_limits() -> None:
    """NFR-010: the deliverer runs several jobs at once; together they stay under the limits."""
    clock = SharedTime()
    limits = SendLimiter(
        per_chat_per_minute=3, global_per_second=5, max_wait_s=600, clock=clock, sleep=clock.sleep
    )
    granted: list[tuple[int, float]] = []

    async def send(chat: int) -> None:
        await limits.acquire(chat)
        granted.append((chat, clock.now))

    await asyncio.gather(*(send(chat) for chat in [1] * 10 + [2] * 4))
    assert len(granted) == 14
    for chat in (1, 2):
        times = sorted(t for c, t in granted if c == chat)
        for i in range(len(times) - 3):
            assert times[i + 3] - times[i] >= 60.0  # never a 4th send inside one minute
    every = sorted(t for _, t in granted)
    for i in range(len(every) - 5):
        assert every[i + 5] - every[i] >= 1.0  # never a 6th send inside one second


async def test_separate_limiters_do_not_see_each_other() -> None:
    """Documents the deployment rule: limits are per process, so run one deliverer per token."""
    clock = FakeTime()
    first = limiter(clock, per_chat_per_minute=3, global_per_second=10)
    second = limiter(clock, per_chat_per_minute=3, global_per_second=10)
    for _ in range(3):
        await first.acquire(1)
        await second.acquire(1)
    assert clock.slept == []  # 6 sends to one chat in no time: two processes would exceed 3
