"""Live listener smoke test against real Telegram (Phase 4 exit criterion, ADR-0011).

    docker compose -f compose.yaml -f compose.dev.yaml run --rm tools \
        python -m polytranslate.apps.listener_smoke --tg-user-id <id>

Needs a stored session (``polytranslate telegram login`` first). It:

1. creates a temporary private channel on the account (or uses ``--chat``),
2. registers it as a source and starts a real :class:`UserListener` (Telethon + PostgreSQL),
3. sends, edits (real change), edits again (whitespace only) and deletes a message,
4. checks the database after each step: message versions, outbox jobs, ``is_deleted``,
5. stops the listener, removes the source and deletes the temporary channel.

Exit code 0 only if every check passed. Message texts are test strings, never user data.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.pool import NullPool

from polytranslate.core.config import Settings, get_settings
from polytranslate.core.logging import configure_logging
from polytranslate.db.engine import (
    SessionFactory,
    create_engine,
    create_session_factory,
    system_scope,
    tenant_scope,
)
from polytranslate.db.models import Message, OutboxJob
from polytranslate.db.repositories import SourceCatalog, SourceRepository, UserDirectory
from polytranslate.jobs import kinds
from polytranslate.listener.store import DbListenerStore
from polytranslate.listener.worker import ListenerExit, UserListener, new_owner_id
from polytranslate.security.crypto import SessionCipher
from polytranslate.telegram.session_store import DbSessionStore

STEP_TIMEOUT_S: Final = 30.0
POLL_S: Final = 0.5
CHANNEL_TITLE: Final = "PolyTranslate listener smoke (safe to delete)"
TEXT_V1: Final = "PolyTranslate smoke: first version"
TEXT_V2: Final = "PolyTranslate smoke: edited version"
# Formatting only: Telegram trims trailing whitespace (MessageNotModified), but bold changes
# the entities and keeps the plain text, so the normalised text hash stays the same.
TEXT_V2_COSMETIC_MD: Final = "**PolyTranslate smoke: edited version**"
MANUAL_STEP_TIMEOUT_S: Final = 180.0
EXPECTED_VERSIONS: Final = 2  # original + one real edit


@dataclass
class Report:
    results: list[tuple[str, bool, str]] = field(default_factory=list)

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.results.append((name, ok, detail))
        mark = "PASS" if ok else "FAIL"
        print(f"[{mark}] {name}" + (f" - {detail}" if detail and not ok else ""), flush=True)
        return ok

    @property
    def ok(self) -> bool:
        return bool(self.results) and all(ok for _, ok, _ in self.results)


@dataclass(frozen=True, slots=True)
class Row:
    id: int
    version: int
    is_deleted: bool


async def _eventually(
    probe: Callable[[], Awaitable[bool]], timeout_s: float = STEP_TIMEOUT_S
) -> bool:
    deadline = time.monotonic() + timeout_s
    while True:
        if await probe():
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(POLL_S)


async def _rows(factory: SessionFactory, user_id: int, source_id: int, tg_id: int) -> list[Row]:
    async with tenant_scope(factory, user_id) as tenant:
        result = await tenant.session.execute(
            select(Message.id, Message.version, Message.is_deleted)
            .where(
                Message.user_id == user_id,
                Message.user_source_id == source_id,
                Message.tg_message_id == tg_id,
            )
            .order_by(Message.version)
        )
        return [Row(int(r[0]), int(r[1]), bool(r[2])) for r in result.all()]


async def _job_kinds(factory: SessionFactory, message_row_ids: Sequence[int]) -> set[str]:
    keys = {
        kinds.dedup_key(kind, row_id): kind
        for row_id in message_row_ids
        for kind in (kinds.TRANSLATE_MESSAGE, kinds.TRANSLATE_EDIT)
    }
    async with system_scope(factory) as scope:
        found = await scope.session.scalars(
            select(OutboxJob.dedup_key).where(OutboxJob.dedup_key.in_(list(keys)))
        )
        return {keys[key] for key in found.all()}


# --------------------------------------------------------------------------- telegram side
class Sender:
    """A second Telethon connection that plays the "channel author"."""

    def __init__(self, settings: Settings, session: str) -> None:
        from telethon import TelegramClient  # noqa: PLC0415 - Telethon only for this tool
        from telethon.sessions import StringSession  # noqa: PLC0415

        assert settings.telegram_api_id is not None  # noqa: S101 - checked by the caller
        assert settings.telegram_api_hash is not None  # noqa: S101
        self.client: Any = TelegramClient(
            StringSession(session),
            settings.telegram_api_id,
            settings.telegram_api_hash.get_secret_value(),
            device_model="PolyTranslate smoke",
            # Only the listener's connection should receive updates for this account.
            receive_updates=False,
        )

    async def __aenter__(self) -> Sender:
        await self.client.connect()
        if not await self.client.is_user_authorized():
            raise RuntimeError("the stored session is not authorised; log in again")
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.client.disconnect()

    async def create_channel(self) -> Any:
        from telethon import functions  # noqa: PLC0415

        result = await self.client(
            functions.channels.CreateChannelRequest(
                title=CHANNEL_TITLE, about="temporary, created by a smoke test", broadcast=True
            )
        )
        return result.chats[0]

    async def delete_channel(self, channel: Any) -> None:
        from telethon import functions  # noqa: PLC0415

        await self.client(functions.channels.DeleteChannelRequest(channel))


# --------------------------------------------------------------------------- main flow
async def _register_source(factory: SessionFactory, user_id: int, entity: Any) -> int:
    from telethon import utils  # noqa: PLC0415

    from polytranslate.listener.telethon_listener import chat_kind  # noqa: PLC0415

    async with tenant_scope(factory, user_id) as tenant:
        chat = await SourceCatalog(tenant).upsert(
            int(utils.get_peer_id(entity)),
            kind=chat_kind(entity),
            title=getattr(entity, "title", None),
            username=getattr(entity, "username", None),
        )
        source = await SourceRepository(tenant).enable(
            chat, access_hash=getattr(entity, "access_hash", None)
        )
        return int(source.id)


async def _remove_source(factory: SessionFactory, user_id: int, source_id: int) -> None:
    async with tenant_scope(factory, user_id) as tenant:
        await SourceRepository(tenant).remove(source_id)


async def _latest_tg_id(factory: SessionFactory, user_id: int, source_id: int) -> int | None:
    async with tenant_scope(factory, user_id) as tenant:
        return await tenant.session.scalar(
            select(Message.tg_message_id)
            .where(Message.user_id == user_id, Message.user_source_id == source_id)
            .order_by(Message.tg_message_id.desc())
            .limit(1)
        )


class Actor:
    """Who changes the channel: this script (same session) or the user on another device.

    Manual mode is the realistic case: the updates come from a different Telegram client,
    exactly like a real channel author.
    """

    def __init__(self, sender: Sender, entity: Any, *, manual: bool) -> None:
        self.sender = sender
        self.entity = entity
        self.manual = manual
        self.timeout_s = MANUAL_STEP_TIMEOUT_S if manual else STEP_TIMEOUT_S

    def _ask(self, what: str) -> None:
        print(f"\n>>> In the channel '{CHANNEL_TITLE}': {what}", flush=True)

    async def send(self) -> int | None:
        if self.manual:
            self._ask("post any text message now")
            return None
        return int((await self.sender.client.send_message(self.entity, TEXT_V1)).id)

    async def edit(self, tg_id: int) -> None:
        if self.manual:
            self._ask("edit that message and change its words")
            return
        await self.sender.client.edit_message(self.entity, tg_id, TEXT_V2)

    async def cosmetic_edit(self, tg_id: int) -> None:
        if self.manual:
            self._ask("edit it again, only making a word bold (same words), then wait")
            return
        await self.sender.client.edit_message(
            self.entity, tg_id, TEXT_V2_COSMETIC_MD, parse_mode="md"
        )

    async def delete(self, tg_id: int) -> None:
        if self.manual:
            self._ask("delete that message")
            return
        await self.sender.client.delete_messages(self.entity, [tg_id])


async def _exercise(
    report: Report, actor: Actor, factory: SessionFactory, uid: int, sid: int
) -> None:
    timeout = actor.timeout_s
    sent_id = await actor.send()
    if sent_id is None:  # manual: learn the id from what the listener stored
        found = await _eventually(lambda: _has_any(factory, uid, sid), timeout)
        if not report.check("new message stored", found):
            return
        latest = await _latest_tg_id(factory, uid, sid)
        assert latest is not None  # noqa: S101 - found just above
        tg_id = int(latest)
    else:
        tg_id = sent_id

    async def stored(min_versions: int) -> bool:
        return len(await _rows(factory, uid, sid, tg_id)) >= min_versions

    if sent_id is not None and not report.check(
        "new message stored", await _eventually(lambda: stored(1), timeout)
    ):
        return
    v1 = await _rows(factory, uid, sid, tg_id)
    report.check(
        "translate.message job queued",
        kinds.TRANSLATE_MESSAGE in await _job_kinds(factory, [v1[0].id]),
    )

    await actor.edit(tg_id)
    if not report.check(
        "real edit stored as version 2", await _eventually(lambda: stored(2), timeout)
    ):
        return
    v2 = await _rows(factory, uid, sid, tg_id)
    report.check(
        "translate.edit job queued",
        kinds.TRANSLATE_EDIT in await _job_kinds(factory, [v2[-1].id]),
        f"versions={[r.version for r in v2]}",
    )

    await actor.cosmetic_edit(tg_id)
    if actor.manual:
        await asyncio.to_thread(input, "    press Enter once the formatting-only edit is saved ")
    # A negative check: give the listener time to (wrongly) store version 3.
    await asyncio.sleep(5.0)
    after = await _rows(factory, uid, sid, tg_id)
    report.check(
        "formatting-only edit ignored",
        len(after) == EXPECTED_VERSIONS,
        f"versions={[r.version for r in after]}",
    )

    await actor.delete(tg_id)

    async def all_deleted() -> bool:
        rows = await _rows(factory, uid, sid, tg_id)
        return bool(rows) and all(r.is_deleted for r in rows)

    report.check("delete marks every version is_deleted", await _eventually(all_deleted, timeout))


async def _has_any(factory: SessionFactory, user_id: int, source_id: int) -> bool:
    return await _latest_tg_id(factory, user_id, source_id) is not None


async def run(
    settings: Settings, *, tg_user_id: int, chat: str | None, keep: bool, manual: bool = True
) -> int:
    if settings.telegram_api_id is None or settings.telegram_api_hash is None:
        print("error: TELEGRAM_API_ID and TELEGRAM_API_HASH are not set", file=sys.stderr)
        return 2
    from polytranslate.listener.telethon_listener import (  # noqa: PLC0415
        telethon_listener_factory,
    )

    report = Report()
    cipher = SessionCipher(settings.key_ring())
    engine = create_engine(settings, poolclass=NullPool)
    try:
        factory = create_session_factory(engine)
        async with system_scope(factory) as scope:
            user_id = (await UserDirectory(scope).get_or_create(tg_user_id)).id
        session = await DbSessionStore(factory, cipher).load(user_id)
        if not report.check("stored session found", session is not None, "run telegram login"):
            return 1
        assert session is not None  # noqa: S101 - checked just above

        async with Sender(settings, session) as sender:
            created = chat is None
            entity = await (sender.create_channel() if created else sender.client.get_entity(chat))
            print(f"test chat: {getattr(entity, 'title', '?')} (temporary={created})", flush=True)
            source_id: int | None = None
            listener_task: asyncio.Task[ListenerExit] | None = None
            try:
                source_id = await _register_source(factory, user_id, entity)
                listener = UserListener(
                    user_id,
                    store=DbListenerStore(factory, cipher),
                    client_factory=telethon_listener_factory(
                        settings.telegram_api_id, settings.telegram_api_hash.get_secret_value()
                    ),
                    owner=new_owner_id(),
                )
                listener_task = asyncio.create_task(listener.run())
                await _eventually(lambda: _settled(listener, listener_task), 30.0)
                started = await _connected(listener, listener_task)
                if report.check("listener connected", started, _exit_detail(listener_task)):
                    await asyncio.sleep(2.0)  # let the update loop settle
                    actor = Actor(sender, entity, manual=manual)
                    await _exercise(report, actor, factory, user_id, source_id)
            finally:
                if listener_task is not None:
                    listener_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await listener_task
                if source_id is not None and not keep:
                    await _remove_source(factory, user_id, source_id)
                if created and not keep:
                    with contextlib.suppress(Exception):
                        await sender.delete_channel(entity)
    finally:
        await engine.dispose()

    passed = sum(ok for _, ok, _ in report.results)
    print(f"\n{passed}/{len(report.results)} checks passed", flush=True)
    return 0 if report.ok else 1


async def _connected(listener: UserListener, task: asyncio.Task[ListenerExit]) -> bool:
    # A crashed task is "done" too: only a real connection that is still running counts.
    return listener.connects >= 1 and not task.done()


async def _settled(listener: UserListener, task: asyncio.Task[ListenerExit]) -> bool:
    """Stop waiting once the listener either connected or stopped."""
    return task.done() or listener.connects >= 1


def _exit_detail(task: asyncio.Task[ListenerExit]) -> str:
    if not task.done():
        return ""
    if task.cancelled():
        return "cancelled"
    exc = task.exception()
    return f"stopped early: {type(exc).__name__}" if exc else f"stopped early: {task.result()}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m polytranslate.apps.listener_smoke")
    parser.add_argument("--tg-user-id", type=int, required=True, help="Telegram user id")
    parser.add_argument(
        "--chat", help="use this existing chat (@username or id) instead of a temporary channel"
    )
    parser.add_argument(
        "--keep", action="store_true", help="keep the source, its rows and the temporary channel"
    )
    parser.add_argument(
        "--auto",
        action="store_true",
        help=(
            "send/edit/delete from this script instead of asking you to do it on your phone. "
            "Telegram may not push updates for actions made with the same session, so the "
            "default manual mode is the reliable check"
        ),
    )
    args = parser.parse_args(argv)
    settings = get_settings()
    configure_logging(settings)
    return asyncio.run(
        run(
            settings,
            tg_user_id=args.tg_user_id,
            chat=args.chat,
            keep=args.keep,
            manual=not args.auto,
        )
    )


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
