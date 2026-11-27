"""Builds the conversation bot from settings (Phase 7).

The sections (account, sources, destination, settings, usage, admin, deletion) are added here
as they are implemented; the controller itself knows none of them.
"""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from polytranslate.bot.account import AccountSection
from polytranslate.bot.controller import BotController, GroupHandler, Section
from polytranslate.bot.store import DbUserRegistry
from polytranslate.bot.ui import Messenger
from polytranslate.core.config import Settings
from polytranslate.core.logging import get_logger
from polytranslate.db.engine import SessionFactory, system_scope
from polytranslate.db.repositories import KeyRegistry
from polytranslate.delivery.bot import BotApi
from polytranslate.security.crypto import SessionCipher
from polytranslate.security.keyring import KeyRing
from polytranslate.telegram.auth import LoginService
from polytranslate.telegram.session_store import DbSessionStore

log = get_logger("polytranslate.bot.wiring")


class BotConfigError(RuntimeError):
    """A setting the bot needs is missing; the message names the setting, never its value."""


@dataclass(slots=True)
class BotApp:
    controller: BotController
    closers: list[Callable[[], Awaitable[None]]] = field(default_factory=list)

    async def aclose(self) -> None:
        for close in reversed(self.closers):
            with contextlib.suppress(Exception):
                await close()


async def build_login(settings: Settings, factory: SessionFactory) -> LoginService:
    """The login service with the encrypted session store (ADR-0008, ADR-0010)."""
    if settings.telegram_api_id is None or settings.telegram_api_hash is None:
        raise BotConfigError("TELEGRAM_API_ID and TELEGRAM_API_HASH are not set")
    ring = KeyRing.from_secret(settings.session_keys)  # KeyRingError names no key material
    async with system_scope(factory) as scope:
        await KeyRegistry(scope).sync(ring.versions, ring.active_version)
    # Imported lazily: Telethon is heavy and only needed once the bot really runs.
    from polytranslate.telegram.telethon_client import telethon_factory  # noqa: PLC0415

    return LoginService(
        telethon_factory(settings.telegram_api_id, settings.telegram_api_hash.get_secret_value()),
        DbSessionStore(factory, SessionCipher(ring)),
    )


async def build_controller(
    settings: Settings,
    factory: SessionFactory,
    messenger: Messenger,
    bot_api: BotApi,
    *,
    login: LoginService | None = None,
) -> BotApp:
    closers: list[Callable[[], Awaitable[None]]] = []
    account = AccountSection(login or await build_login(settings, factory))
    closers.append(account.aclose)
    sections: list[Section] = [account]
    group_handler: GroupHandler | None = None
    del bot_api  # used by the destination section
    controller = BotController(
        messenger,
        DbUserRegistry(factory),
        admin_ids=settings.admin_ids,
        sections=sections,
        group_handler=group_handler,
    )
    return BotApp(controller=controller, closers=closers)
