"""Long-running service entrypoints (Phase 4: ADR-0011, Phase 5: ADR-0012).

    polytranslate listener [--shard-index N --shard-count M]
    polytranslate relay
    polytranslate translator

All stop cleanly on SIGTERM / SIGINT (``docker compose stop``), releasing their leases.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
from typing import Any

from polytranslate.core.config import Settings
from polytranslate.core.logging import get_logger
from polytranslate.db.engine import create_engine, create_session_factory
from polytranslate.jobs import kinds
from polytranslate.jobs.outbox import OutboxRelay, TaskiqPublisher, redis_broker
from polytranslate.listener.store import DbListenerStore
from polytranslate.listener.worker import ShardSupervisor, UserListener, new_owner_id
from polytranslate.security.crypto import SessionCipher
from polytranslate.translation.factory import build_gateway, default_limits
from polytranslate.translation.store import DbTranslationStore
from polytranslate.translation.worker import TranslationWorker, WorkerConfig

log = get_logger("polytranslate.services")


def _stop_event() -> asyncio.Event:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError, RuntimeError):  # Windows dev runs
            loop.add_signal_handler(sig, stop.set)
    return stop


async def run_listener(settings: Settings, *, shard_index: int, shard_count: int) -> int:
    if settings.telegram_api_id is None or settings.telegram_api_hash is None:
        log.error("listener_not_configured", missing="TELEGRAM_API_ID/TELEGRAM_API_HASH")
        return 2
    # Imported lazily: only this service needs Telethon.
    from polytranslate.listener.telethon_listener import (  # noqa: PLC0415
        telethon_listener_factory,
    )

    cipher = SessionCipher(settings.key_ring())
    engine = create_engine(settings)
    try:
        store = DbListenerStore(create_session_factory(engine), cipher)
        client_factory = telethon_listener_factory(
            settings.telegram_api_id, settings.telegram_api_hash.get_secret_value()
        )
        owner = new_owner_id()

        def make_listener(user_id: int) -> UserListener:
            return UserListener(user_id, store=store, client_factory=client_factory, owner=owner)

        supervisor = ShardSupervisor(
            store, make_listener, shard_index=shard_index, shard_count=shard_count
        )
        await supervisor.run(_stop_event())
    finally:
        await engine.dispose()
    return 0


async def run_relay(settings: Settings) -> int:
    broker = redis_broker(settings.redis_url().get_secret_value())
    engine = create_engine(settings)
    try:
        await broker.startup()
        relay = OutboxRelay(create_session_factory(engine), TaskiqPublisher(broker))
        await relay.run(_stop_event())
    finally:
        with contextlib.suppress(Exception):
            await broker.shutdown()
        await engine.dispose()
    return 0


TRANSLATION_KINDS = tuple(sorted(kinds.ALL))


def register_translation_tasks(broker: Any, worker: TranslationWorker) -> tuple[str, ...]:
    """One Taskiq task per job kind; the task name is the kind the relay publishes.

    The message carries only the outbox row id. The outcome (an enum value) is the task result;
    message text never leaves the worker.
    """

    async def translate_job(job_id: int) -> str:
        return (await worker.handle(job_id)).value

    for kind in TRANSLATION_KINDS:
        broker.register_task(translate_job, task_name=kind)
    return TRANSLATION_KINDS


def worker_config(settings: Settings) -> WorkerConfig:
    return WorkerConfig(
        default_limits=default_limits(settings),
        warn_ratio=settings.quota_warn_ratio,
        shared_cache_enabled=settings.shared_cache_enabled,
    )


async def run_translator(settings: Settings) -> int:
    # Imported lazily: only this service runs a Taskiq receiver.
    from redis.asyncio import Redis  # noqa: PLC0415
    from taskiq.receiver import Receiver  # noqa: PLC0415

    broker = redis_broker(settings.redis_url().get_secret_value())
    broker.is_worker_process = True
    redis_client: Any = Redis.from_url(settings.redis_url().get_secret_value())
    gateway = build_gateway(settings, redis_client=redis_client)
    engine = create_engine(settings)
    try:
        worker = TranslationWorker(
            DbTranslationStore(create_session_factory(engine)),
            gateway,
            config=worker_config(settings),
        )
        register_translation_tasks(broker, worker)
        receiver = Receiver(
            broker,
            max_async_tasks=settings.translation_worker_concurrency,
            propagate_exceptions=False,
        )
        log.info(
            "translator_started",
            providers=list(settings.translation_providers),
            concurrency=settings.translation_worker_concurrency,
        )
        await receiver.listen(_stop_event())
    finally:
        with contextlib.suppress(Exception):
            await broker.shutdown()
        with contextlib.suppress(Exception):
            await gateway.aclose()
        with contextlib.suppress(Exception):
            await redis_client.aclose()
        await engine.dispose()
    return 0
