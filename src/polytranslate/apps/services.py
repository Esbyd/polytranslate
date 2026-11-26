"""Long-running service entrypoints: ``listener`` and ``relay`` (Phase 4, ADR-0011).

    polytranslate listener [--shard-index N --shard-count M]
    polytranslate relay

Both stop cleanly on SIGTERM / SIGINT (``docker compose stop``), releasing their leases.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal

from polytranslate.core.config import Settings
from polytranslate.core.logging import get_logger
from polytranslate.db.engine import create_engine, create_session_factory
from polytranslate.jobs.outbox import OutboxRelay, TaskiqPublisher, redis_broker
from polytranslate.listener.store import DbListenerStore
from polytranslate.listener.worker import ShardSupervisor, UserListener, new_owner_id
from polytranslate.security.crypto import SessionCipher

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
