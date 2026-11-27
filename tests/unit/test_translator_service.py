"""Translator service wiring: Taskiq task names, worker config and CLI commands (ADR-0012)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from taskiq import InMemoryBroker

from polytranslate.apps import cli, services
from polytranslate.core.config import Settings
from polytranslate.jobs import kinds
from polytranslate.translation.worker import JobOutcome


class _RecordingWorker:
    def __init__(self) -> None:
        self.handled: list[int] = []

    async def handle(self, job_id: int) -> JobOutcome:
        self.handled.append(job_id)
        return JobOutcome.DONE


def test_every_job_kind_gets_a_task_named_after_it() -> None:
    broker = InMemoryBroker()
    names = services.register_translation_tasks(broker, _RecordingWorker())  # type: ignore[arg-type]
    assert set(names) == set(kinds.ALL)
    assert set(broker.get_all_tasks()) >= set(kinds.ALL)


@pytest.mark.parametrize("kind", sorted(kinds.ALL))
async def test_published_job_id_reaches_the_worker(kind: str) -> None:
    from taskiq.kicker import AsyncKicker

    broker = InMemoryBroker()
    worker = _RecordingWorker()
    services.register_translation_tasks(broker, worker)  # type: ignore[arg-type]
    await broker.startup()
    try:
        # Same call the relay makes (TaskiqPublisher): task by name, only the row id.
        kicker: Any = AsyncKicker(kind, broker, {})
        task = await kicker.kiq(17)
        result = await task.wait_result(timeout=5)
    finally:
        await broker.shutdown()
    assert worker.handled == [17]
    assert result.return_value == JobOutcome.DONE.value


def test_worker_config_comes_from_settings(make_settings: Any) -> None:
    settings = make_settings(
        quota_daily_count=50,
        quota_monthly_usd=Decimal("2.5"),
        quota_warn_ratio=Decimal("0.9"),
        shared_cache_enabled=False,
    )
    cfg = services.worker_config(settings)
    assert cfg.default_limits.daily_count == 50
    assert cfg.default_limits.monthly_usd == Decimal("2.5")
    assert cfg.warn_ratio == Decimal("0.9")
    assert cfg.shared_cache_enabled is False


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["translator"], ("translator", None)),
        (["relay"], ("relay", None)),
        (["listener", "--shard-index", "1", "--shard-count", "3"], ("listener", (1, 3))),
    ],
)
def test_service_commands_are_dispatched(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], expected: tuple[str, object]
) -> None:
    seen: list[tuple[str, object]] = []

    async def fake_translator(settings: Settings) -> int:
        seen.append(("translator", None))
        return 0

    async def fake_relay(settings: Settings) -> int:
        seen.append(("relay", None))
        return 0

    async def fake_listener(settings: Settings, *, shard_index: int, shard_count: int) -> int:
        seen.append(("listener", (shard_index, shard_count)))
        return 0

    monkeypatch.setenv("POSTGRES_PW", "test-only-pg")
    monkeypatch.setenv("REDIS_PW", "test-only-redis")
    monkeypatch.setattr(services, "run_translator", fake_translator)
    monkeypatch.setattr(services, "run_relay", fake_relay)
    monkeypatch.setattr(services, "run_listener", fake_listener)
    assert cli.main(argv) == 0
    assert seen == [expected]
