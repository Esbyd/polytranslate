"""Long-running service entrypoints (Phase 4: ADR-0011, Phase 5: ADR-0012, Phase 6: delivery).

    polytranslate listener [--shard-index N --shard-count M]
    polytranslate relay
    polytranslate translator
    polytranslate deliverer
    polytranslate janitor

The relay publishes each job kind to its own Redis queue; the translator and the deliverer each
listen on one. All stop cleanly on SIGTERM / SIGINT (``docker compose stop``), releasing their
leases.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
from typing import Any

from polytranslate.core.config import Settings
from polytranslate.core.heartbeat import heartbeat
from polytranslate.core.logging import get_logger
from polytranslate.db.engine import create_engine, create_session_factory
from polytranslate.delivery.ratelimit import SendLimiter
from polytranslate.delivery.store import DbDeliveryStore
from polytranslate.delivery.worker import DeliveryConfig, DeliveryWorker
from polytranslate.domain.health import Thresholds
from polytranslate.jobs import kinds
from polytranslate.jobs.outbox import OutboxRelay, RoutingPublisher, TaskiqPublisher, redis_broker
from polytranslate.jobs.receiver import listen_until_stopped
from polytranslate.listener.store import DbListenerStore
from polytranslate.listener.worker import (
    ListenerConfig,
    ShardSupervisor,
    UserListener,
    new_owner_id,
)
from polytranslate.media.janitor import DbJanitorStore, Janitor, JanitorConfig
from polytranslate.media.storage import MediaStorage
from polytranslate.monitoring import DbHealthSource, Monitor, MonitorConfig, render_status
from polytranslate.security.crypto import SessionCipher
from polytranslate.translation.factory import build_gateway, default_limits, global_limits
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


def listener_config(settings: Settings) -> ListenerConfig:
    return ListenerConfig(
        media_max_bytes=settings.media_max_bytes,
        media_ttl_s=settings.media_ttl_s,
        media_attempts=settings.media_download_attempts,
    )


def janitor_config(settings: Settings) -> JanitorConfig:
    return JanitorConfig(
        media_ttl_s=settings.media_ttl_s,
        retention_days=settings.message_retention_days,
        every_s=settings.cleanup_every_s,
    )


def monitor_config(settings: Settings) -> MonitorConfig:
    return MonitorConfig(
        every_s=settings.monitor_every_s,
        cooldown_s=settings.alert_cooldown_s,
        thresholds=Thresholds(backlog_s=settings.alert_backlog_s),
    )


async def outbox_status(settings: Settings, *, check: bool) -> tuple[str, int]:
    """``polytranslate outbox-status``: JSON counts and the alerts that hold now."""
    thresholds = monitor_config(settings).thresholds
    engine = create_engine(settings)
    try:
        snapshot = await DbHealthSource(create_session_factory(engine)).snapshot(thresholds)
    finally:
        await engine.dispose()
    return render_status(snapshot, thresholds, check=check)


async def run_janitor(settings: Settings) -> int:
    """TTL cleanup of temporary media and old pipeline rows (DEC-04, NFR-015)."""
    engine = create_engine(settings)
    try:
        janitor = Janitor(
            DbJanitorStore(create_session_factory(engine)),
            MediaStorage(settings.media_dir),
            janitor_config(settings),
        )
        async with heartbeat("janitor"):
            await janitor.run(_stop_event())
    finally:
        await engine.dispose()
    return 0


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
        store = DbListenerStore(
            create_session_factory(engine), cipher, media_max_bytes=settings.media_max_bytes
        )
        client_factory = telethon_listener_factory(
            settings.telegram_api_id, settings.telegram_api_hash.get_secret_value()
        )
        owner = new_owner_id()
        config = listener_config(settings)
        storage = MediaStorage(settings.media_dir)

        def make_listener(user_id: int) -> UserListener:
            return UserListener(
                user_id,
                store=store,
                client_factory=client_factory,
                owner=owner,
                config=config,
                storage=storage,
            )

        supervisor = ShardSupervisor(
            store, make_listener, shard_index=shard_index, shard_count=shard_count
        )
        async with heartbeat("listener"):
            await supervisor.run(_stop_event())
    finally:
        await engine.dispose()
    return 0


QUEUES: tuple[str, ...] = (kinds.QUEUE_TRANSLATION, kinds.QUEUE_DELIVERY)


async def run_relay(settings: Settings) -> int:
    url = settings.redis_url().get_secret_value()
    brokers = {queue: redis_broker(url, queue_name=queue) for queue in QUEUES}
    engine = create_engine(settings)
    try:
        for broker in brokers.values():
            await broker.startup()
        publisher = RoutingPublisher(
            {queue: TaskiqPublisher(broker) for queue, broker in brokers.items()}
        )
        relay = OutboxRelay(create_session_factory(engine), publisher)
        async with heartbeat("relay"):
            await relay.run(_stop_event())
    finally:
        for broker in brokers.values():
            with contextlib.suppress(Exception):
                await broker.shutdown()
        await engine.dispose()
    return 0


TRANSLATION_KINDS = tuple(sorted(kinds.TRANSLATION))
DELIVERY_KINDS = tuple(sorted(kinds.DELIVERY))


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
        global_limits=global_limits(settings),
        kill_switch=settings.quota_kill_switch,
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

        async def listen(stop: asyncio.Event) -> None:
            # A new receiver per attempt: one whose task group failed is not reusable.
            receiver = Receiver(
                broker,
                max_async_tasks=settings.translation_worker_concurrency,
                propagate_exceptions=False,
            )
            await receiver.listen(stop)

        log.info(
            "translator_started",
            providers=list(settings.translation_providers),
            concurrency=settings.translation_worker_concurrency,
        )
        async with heartbeat("translator"):
            await listen_until_stopped(listen, _stop_event(), service="translator")
    finally:
        with contextlib.suppress(Exception):
            await broker.shutdown()
        with contextlib.suppress(Exception):
            await gateway.aclose()
        with contextlib.suppress(Exception):
            await redis_client.aclose()
        await engine.dispose()
    return 0


def register_delivery_tasks(broker: Any, worker: DeliveryWorker) -> tuple[str, ...]:
    """Same contract as :func:`register_translation_tasks`, on the delivery queue."""

    async def deliver_job(job_id: int) -> str:
        return (await worker.handle(job_id)).value

    for kind in DELIVERY_KINDS:
        broker.register_task(deliver_job, task_name=kind)
    return DELIVERY_KINDS


def delivery_config(settings: Settings) -> DeliveryConfig:
    return DeliveryConfig(topic_template=settings.topic_name_template)


def send_limiter(settings: Settings) -> SendLimiter:
    return SendLimiter(
        per_chat_per_minute=settings.delivery_per_chat_per_minute,
        global_per_second=settings.delivery_global_per_second,
        max_wait_s=settings.delivery_max_wait_s,
    )


async def run_deliverer(settings: Settings) -> int:
    if settings.bot_token is None:
        log.error("deliverer_not_configured", missing="BOT_TOKEN")
        return 2
    # Imported lazily: only this service needs aiogram and a Taskiq receiver.
    from taskiq.receiver import Receiver  # noqa: PLC0415

    from polytranslate.delivery.aiogram_bot import AiogramBot  # noqa: PLC0415

    broker = redis_broker(settings.redis_url().get_secret_value(), queue_name=kinds.QUEUE_DELIVERY)
    broker.is_worker_process = True
    bot = AiogramBot(settings.bot_token.get_secret_value())
    engine = create_engine(settings)
    try:
        worker = DeliveryWorker(
            DbDeliveryStore(create_session_factory(engine)),
            bot,
            send_limiter(settings),
            config=delivery_config(settings),
            storage=MediaStorage(settings.media_dir),  # Phase 8: reads the shared media volume
        )
        register_delivery_tasks(broker, worker)

        async def listen(stop: asyncio.Event) -> None:
            receiver = Receiver(
                broker,
                max_async_tasks=settings.delivery_worker_concurrency,
                propagate_exceptions=False,
            )
            await receiver.listen(stop)

        log.info("deliverer_started", concurrency=settings.delivery_worker_concurrency)
        async with heartbeat("deliverer"):
            await listen_until_stopped(listen, _stop_event(), service="deliverer")
    finally:
        with contextlib.suppress(Exception):
            await broker.shutdown()
        with contextlib.suppress(Exception):
            await bot.aclose()
        await engine.dispose()
    return 0


async def run_bot(settings: Settings) -> int:
    """The conversation bot (Phase 7), long polling. Run exactly one replica: login flows and
    pending answers live in this process's memory (ADR-0010)."""
    if settings.bot_token is None:
        log.error("bot_not_configured", missing="BOT_TOKEN")
        return 2
    # Imported lazily: only this service runs the aiogram dispatcher.
    from polytranslate.bot.aiogram_app import AiogramMessenger, run_polling  # noqa: PLC0415
    from polytranslate.bot.wiring import BotConfigError, build_controller  # noqa: PLC0415
    from polytranslate.core.errors import KeyRingError  # noqa: PLC0415
    from polytranslate.delivery.aiogram_bot import AiogramBot  # noqa: PLC0415

    bot = AiogramBot(settings.bot_token.get_secret_value())
    engine = create_engine(settings)
    app = None
    try:
        factory = create_session_factory(engine)
        try:
            app = await build_controller(settings, factory, AiogramMessenger(bot.client), bot)
        except (BotConfigError, KeyRingError) as exc:
            # An expected setup problem: the reason names the setting, a traceback adds nothing.
            log.error("bot_not_configured", reason=str(exc))  # noqa: TRY400
            return 2
        log.info("bot_started", admins=len(settings.admin_ids))
        stop = _stop_event()
        # Admin alerts (Phase 9) run next to polling and stop with it.
        monitor = Monitor(
            DbHealthSource(factory), bot, settings.admin_ids, monitor_config(settings)
        )
        monitor_task = asyncio.create_task(monitor.run(stop), name="monitor")
        try:
            async with heartbeat("bot"):
                await run_polling(bot.client, app.controller, stop)
        finally:
            stop.set()
            monitor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await monitor_task
    finally:
        if app is not None:
            with contextlib.suppress(Exception):
                await app.aclose()
        with contextlib.suppress(Exception):
            await bot.aclose()
        await engine.dispose()
    return 0
