"""Database integration tests: migrations, tenant isolation (RLS) and key rotation (ADR-0008/9).

They run against a throw-away database next to the real one, so the dev data is never touched::

    docker compose -f compose.yaml -f compose.dev.yaml run --rm -e PT_INTEGRATION=1 tools \
        pytest -m integration
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any, Final

import asyncpg
import pytest
from sqlalchemy import func, insert, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from polytranslate.core.config import DEFAULT_SECRETS_DIR, SECRETS_DIR_ENV, Settings, get_settings
from polytranslate.core.errors import DecryptionError, NotFoundError
from polytranslate.db import migrate, rls
from polytranslate.db.base import Base
from polytranslate.db.engine import (
    SessionFactory,
    create_engine,
    create_session_factory,
    system_scope,
    tenant_scope,
)
from polytranslate.db.models import (
    ChatKind,
    DestinationGroup,
    MediaStatus,
    Message,
    MessageMedia,
    OutboxJob,
    OutboxStatus,
    SessionStatus,
    SourceChat,
    TelegramSession,
    User,
    UserSource,
)
from polytranslate.db.pipeline import IngestOutcome, LeaseLostError, OutboxRepository
from polytranslate.db.repositories import (
    DestinationRepository,
    KeyRegistry,
    SessionRepository,
    UserDirectory,
    rotate_sessions,
)
from polytranslate.domain.media import MB, MediaInfo, MediaKind
from polytranslate.domain.messages import FilterReason
from polytranslate.jobs import kinds
from polytranslate.jobs.outbox import OutboxRelay, RelayConfig
from polytranslate.listener.events import IncomingMessage
from polytranslate.listener.store import DbListenerStore
from polytranslate.security.crypto import SessionCipher, session_context
from polytranslate.security.keyring import KeyRing, generate_key

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("PT_INTEGRATION") != "1", reason="PT_INTEGRATION != 1"),
]

TEST_DB: Final = "polytranslate_it"


# --------------------------------------------------------------------------- helpers
async def _admin_execute(settings: Settings, *statements: str) -> None:
    conn = await asyncpg.connect(dsn=settings.postgres_dsn().get_secret_value())
    try:
        for statement in statements:
            await conn.execute(statement)
    finally:
        await conn.close()


async def _public_tables(settings: Settings) -> set[str]:
    conn = await asyncpg.connect(dsn=settings.postgres_dsn().get_secret_value())
    try:
        rows = await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        return {row["tablename"] for row in rows}
    finally:
        await conn.close()


async def _rls_flags(settings: Settings) -> dict[str, tuple[bool, bool]]:
    conn = await asyncpg.connect(dsn=settings.postgres_dsn().get_secret_value())
    try:
        rows = await conn.fetch(
            "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
            "WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'"
        )
        return {row["relname"]: (row[1], row[2]) for row in rows}
    finally:
        await conn.close()


def _new_tg_id() -> int:
    return secrets.randbelow(2**40) + 1


# --------------------------------------------------------------------------- fixtures
def _real_env(database: str | None = None) -> dict[str, str]:
    env = {
        SECRETS_DIR_ENV: os.environ.get("PT_REAL_SECRETS_DIR", DEFAULT_SECRETS_DIR),
        "POSTGRES_HOST": "postgres",
        "REDIS_HOST": "redis",
    }
    if database is not None:
        env["POSTGRES_DB"] = database
    return env


def _settings_from(mp: pytest.MonkeyPatch, env: dict[str, str]) -> Settings:
    for name, value in env.items():
        mp.setenv(name, value)
    get_settings.cache_clear()
    return get_settings()


@pytest.fixture(scope="module")
def db_settings() -> Iterator[Settings]:
    """A freshly created and migrated database; downgraded and dropped afterwards."""
    drop = f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)"  # constant identifier, no input
    with pytest.MonkeyPatch.context() as mp:
        admin = _settings_from(mp, _real_env())
        asyncio.run(_admin_execute(admin, drop, f"CREATE DATABASE {TEST_DB}"))
        settings = _settings_from(mp, _real_env(TEST_DB))
        migrate.upgrade("head")
        try:
            yield settings
        finally:
            _settings_from(mp, _real_env(TEST_DB))
            migrate.downgrade("base")
            get_settings.cache_clear()
    asyncio.run(_admin_execute(admin, drop))


@pytest.fixture(autouse=True)
def _db_env(_isolated_env: None, db_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """The global autouse fixture hides all configuration; point Alembic at the test DB again."""
    _settings_from(monkeypatch, _real_env(TEST_DB))


@pytest.fixture
async def factory(db_settings: Settings) -> AsyncIterator[SessionFactory]:
    engine = create_engine(db_settings, poolclass=NullPool)
    try:
        yield create_session_factory(engine)
    finally:
        await engine.dispose()


async def _make_user(factory: SessionFactory) -> int:
    async with system_scope(factory) as scope:
        user = await UserDirectory(scope).get_or_create(_new_tg_id())
        return user.id


async def _sync_keys(factory: SessionFactory, ring: KeyRing) -> None:
    async with system_scope(factory) as scope:
        await KeyRegistry(scope).sync(ring.versions, ring.active_version)


# --------------------------------------------------------------------------- migrations
def test_migration_down_and_up(db_settings: Settings) -> None:
    expected = set(Base.metadata.tables) | {"alembic_version"}
    assert asyncio.run(_public_tables(db_settings)) == expected

    migrate.downgrade("base")
    assert asyncio.run(_public_tables(db_settings)) <= {"alembic_version"}

    migrate.upgrade("head")
    assert asyncio.run(_public_tables(db_settings)) == expected
    flags = asyncio.run(_rls_flags(db_settings))
    for table in (*rls.TENANT_TABLES, *rls.SYSTEM_TABLES):
        assert flags[table] == (True, True), table


# --------------------------------------------------------------------------- tenant isolation
async def test_tenant_cannot_read_or_reference_other_tenant(factory: SessionFactory) -> None:
    user_a, user_b = await _make_user(factory), await _make_user(factory)
    async with tenant_scope(factory, user_a) as tenant:
        dest_a = await DestinationRepository(tenant).add(-1001, title="A", is_forum=True)

    async with tenant_scope(factory, user_b) as tenant:
        # Repository layer: foreign ids look like missing ids.
        with pytest.raises(NotFoundError):
            await DestinationRepository(tenant).get(dest_a.id)
        # RLS layer: even an unfiltered query sees only B's rows.
        assert await tenant.session.scalar(select(func.count()).select_from(DestinationGroup)) == 0
        assert list(await tenant.session.scalars(select(User.id))) == [user_b]
        # WITH CHECK: B cannot write rows owned by A.
        with pytest.raises(DBAPIError, match="row-level security"):
            async with tenant.session.begin_nested():
                await tenant.session.execute(
                    insert(DestinationGroup).values(user_id=user_a, tg_chat_id=-1002)
                )

    async with tenant_scope(factory, user_a) as tenant:
        assert (await DestinationRepository(tenant).get(dest_a.id)).title == "A"


async def test_runtime_login_has_no_rights_of_its_own(db_settings: Settings) -> None:
    """Services log in as the runtime role: without SET ROLE it can read nothing (NOINHERIT)."""
    if db_settings.postgres_app_pw is None:
        pytest.skip("postgres_app_pw is not configured: services use the owner login (dev)")
    conn = await asyncpg.connect(dsn=db_settings.app_dsn().get_secret_value())
    try:
        flags = await conn.fetchrow(
            "SELECT rolsuper, rolbypassrls, rolinherit, rolcreaterole, rolcreatedb "
            "FROM pg_roles WHERE rolname = current_user"
        )
        assert flags is not None
        assert tuple(flags) == (False, False, False, False, False)
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.fetchval("SELECT count(*) FROM users")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute("CREATE TABLE runtime_may_not_create (id int)")
        # The one thing it may do: become the RLS-bound application role.
        async with conn.transaction():
            await conn.execute(f"SET LOCAL ROLE {rls.APP_ROLE}")
            assert await conn.fetchval("SELECT count(*) FROM users") == 0  # no scope, no rows
    finally:
        await conn.close()


async def test_no_scope_sees_nothing(factory: SessionFactory) -> None:
    await _make_user(factory)
    async with factory() as session, session.begin():
        await session.execute(text(f"SET LOCAL ROLE {rls.APP_ROLE}"))
        assert await session.scalar(select(func.count()).select_from(User)) == 0


async def _system_execute(factory: SessionFactory, sql: str) -> None:
    async with system_scope(factory) as scope:
        await scope.session.execute(text(sql))


async def _owner_execute(settings: Settings, sql: str) -> None:
    """Runs as the connecting (owner) role, i.e. without the application role's limits."""
    engine = create_engine(settings, owner=True, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.execute(select(func.set_config("app.system", "on", True)))
            await conn.execute(text(sql))
    finally:
        await engine.dispose()


async def test_audit_log_is_append_only(factory: SessionFactory, db_settings: Settings) -> None:
    await _system_execute(factory, "INSERT INTO audit_logs (actor_tg_id, action) VALUES (1, 't')")
    # The application role has no UPDATE/DELETE grant ...
    with pytest.raises(DBAPIError, match="permission denied"):
        await _system_execute(factory, "DELETE FROM audit_logs")
    with pytest.raises(DBAPIError, match="permission denied"):
        await _system_execute(factory, "UPDATE audit_logs SET action = 'changed'")
    # ... and the trigger blocks even the owner role.
    with pytest.raises(DBAPIError, match="append-only"):
        await _owner_execute(db_settings, "DELETE FROM audit_logs")


# --------------------------------------------------------------------------- sessions & rotation
async def test_session_storage_and_key_rotation(factory: SessionFactory) -> None:
    ring_v1 = KeyRing({1: generate_key()})
    await _sync_keys(factory, ring_v1)
    user_a, user_b = await _make_user(factory), await _make_user(factory)
    plaintext = b"telethon-session-" + secrets.token_bytes(16)

    async with tenant_scope(factory, user_a) as tenant:
        repo = SessionRepository(tenant, SessionCipher(ring_v1))
        await repo.store(b"old session")
        session_id = await repo.store(plaintext)  # revokes the previous one
        assert await repo.load_active() == plaintext
        statuses = await tenant.session.scalars(select(TelegramSession.status))
        assert sorted(statuses) == [SessionStatus.ACTIVE, SessionStatus.REVOKED]
        stored = await tenant.session.scalar(
            select(TelegramSession.ciphertext).where(TelegramSession.id == session_id)
        )
        assert stored is not None
        assert plaintext not in stored

    # The ciphertext is bound to its owner: it is useless under another user's context.
    with pytest.raises(DecryptionError):
        SessionCipher(ring_v1).decrypt(
            stored, context=session_context(session_id=session_id, user_id=user_b)
        )
    async with tenant_scope(factory, user_b) as tenant:
        assert await SessionRepository(tenant, SessionCipher(ring_v1)).load_active() is None

    # Rotation: add v2, re-encrypt everything, then v1 can be dropped from the ring.
    ring_v2 = ring_v1.with_new_key()
    await _sync_keys(factory, ring_v2)
    async with system_scope(factory) as scope:
        assert await rotate_sessions(scope, SessionCipher(ring_v2)) >= 2
    async with system_scope(factory) as scope:
        assert await rotate_sessions(scope, SessionCipher(ring_v2)) == 0

    only_v2 = KeyRing({2: ring_v2.key(2)})
    async with tenant_scope(factory, user_a) as tenant:
        repo = SessionRepository(tenant, SessionCipher(only_v2))
        assert await repo.load_active() == plaintext
        versions = set(await tenant.session.scalars(select(TelegramSession.key_version)))
        assert versions == {2}


# --------------------------------------------------------------------------- login session store
async def test_db_session_store_lifecycle(factory: SessionFactory) -> None:
    """The store the login service uses (FR-007..FR-009), on the real schema and RLS."""
    from polytranslate.telegram.session_store import DbSessionStore

    ring = KeyRing({1: generate_key()})
    await _sync_keys(factory, ring)
    store = DbSessionStore(factory, SessionCipher(ring))
    user_a, user_b = await _make_user(factory), await _make_user(factory)
    session_a = "string-session-" + secrets.token_urlsafe(16)

    assert await store.load(user_a) is None
    assert not await store.needs_relogin(user_a)

    await store.save(user_a, session_a, dc_id=4)
    assert await store.load(user_a) == session_a
    assert await store.load(user_b) is None  # RLS: another tenant sees nothing
    async with tenant_scope(factory, user_a) as tenant:
        assert await tenant.session.scalar(select(TelegramSession.dc_id)) == 4

    # Telegram revoked the session: it is kept as INVALID and the user must log in again.
    await store.mark_invalid(user_a)
    assert await store.load(user_a) is None
    assert await store.needs_relogin(user_a)
    assert not await store.needs_relogin(user_b)

    # A new login clears the "needs re-login" state.
    await store.save(user_a, session_a, dc_id=2)
    assert not await store.needs_relogin(user_a)

    # FR-008: disconnect deletes every row of this user, and only this user's rows.
    await store.save(user_b, "other-" + secrets.token_urlsafe(8), dc_id=None)
    assert await store.purge(user_a)
    assert not await store.purge(user_a)  # nothing left the second time
    async with tenant_scope(factory, user_a) as tenant:
        assert await tenant.session.scalar(select(func.count()).select_from(TelegramSession)) == 0
    assert await store.load(user_b) is not None


# --------------------------------------------------------------------------- listener pipeline
async def _make_source(
    factory: SessionFactory,
    user_id: int,
    *,
    kind: ChatKind = ChatKind.CHANNEL,
    settings: dict[str, object] | None = None,
) -> tuple[int, int]:
    """Returns ``(user_source_id, tg_chat_id)``."""
    tg_chat_id = -(10**12) - _new_tg_id()
    async with system_scope(factory) as scope:
        chat_id = await scope.session.scalar(
            insert(SourceChat).values(tg_chat_id=tg_chat_id, kind=kind).returning(SourceChat.id)
        )
    async with tenant_scope(factory, user_id) as tenant:
        source_id = await tenant.session.scalar(
            insert(UserSource)
            .values(user_id=user_id, source_chat_id=chat_id, settings=settings or {})
            .returning(UserSource.id)
        )
    assert source_id is not None
    return source_id, tg_chat_id


async def _pause_source(factory: SessionFactory, user_id: int, source_id: int) -> None:
    async with tenant_scope(factory, user_id) as tenant:
        await tenant.session.execute(
            update(UserSource).where(UserSource.id == source_id).values(is_active=False)
        )


def _incoming(
    chat_id: int, message_id: int, body: str | None = "hello", **extra: Any
) -> IncomingMessage:
    return IncomingMessage(
        chat_id=chat_id, message_id=message_id, date=datetime.now(UTC), text=body, **extra
    )


def _listener_store(factory: SessionFactory) -> DbListenerStore:
    return DbListenerStore(factory, SessionCipher(KeyRing({1: generate_key()})))


async def test_listener_stores_media_metadata(factory: SessionFactory) -> None:
    """FR-036 / P0-08: metadata only, with the size limit and the protected rule applied."""
    store = DbListenerStore(
        factory, SessionCipher(KeyRing({1: generate_key()})), media_max_bytes=10 * MB
    )
    user = await _make_user(factory)
    source_id, chat = await _make_source(factory, user)
    token = await store.acquire(user, "proc", 30)
    assert token is not None

    def media(message_id: int, size: int | None, **extra: Any) -> IncomingMessage:
        info = MediaInfo(
            kind=MediaKind.VIDEO,
            file_unique_id=f"document:{message_id}",
            size_bytes=size,
            mime_type="video/mp4",
            file_name="clip.mp4",
        )
        return _incoming(chat, message_id, None, has_media=True, media=info, **extra)

    small = await store.record_new(user, token, source_id, media(1, 2 * MB))
    large = await store.record_new(user, token, source_id, media(2, 20 * MB))
    flagged = await store.record_new(user, token, source_id, media(3, 1 * MB, is_protected=True))
    again = await store.record_new(user, token, source_id, media(1, 2 * MB))
    assert {small.outcome, large.outcome, flagged.outcome} == {IngestOutcome.STORED}
    assert again.outcome is IngestOutcome.DUPLICATE  # no second media row either

    # A chat marked protected in the catalogue protects every message, flag or not.
    async with system_scope(factory) as scope:
        await scope.session.execute(
            update(SourceChat).where(SourceChat.tg_chat_id == chat).values(is_protected=True)
        )
    catalogue = await store.record_new(user, token, source_id, media(4, 1 * MB))

    async with tenant_scope(factory, user) as tenant:
        rows = (
            await tenant.session.execute(
                select(
                    MessageMedia.message_id,
                    MessageMedia.kind,
                    MessageMedia.status,
                    MessageMedia.error_code,
                    MessageMedia.size_bytes,
                    MessageMedia.mime_type,
                    MessageMedia.file_name,
                ).order_by(MessageMedia.message_id)
            )
        ).all()
    assert [tuple(row) for row in rows] == [
        (small.message_id, "video", MediaStatus.PENDING, None, 2 * MB, "video/mp4", "clip.mp4"),
        (large.message_id, "video", MediaStatus.SKIPPED, "too_large", 20 * MB, "video/mp4",
         "clip.mp4"),
        (flagged.message_id, "video", MediaStatus.SKIPPED, "protected", 1 * MB, "video/mp4",
         "clip.mp4"),
        (catalogue.message_id, "video", MediaStatus.SKIPPED, "protected", 1 * MB, "video/mp4",
         "clip.mp4"),
    ]  # fmt: skip

    # RLS: another tenant sees none of it; a stored file needs a path and an expiry.
    other = await _make_user(factory)
    async with tenant_scope(factory, other) as tenant:
        assert await tenant.session.scalar(select(func.count()).select_from(MessageMedia)) == 0
    with pytest.raises(DBAPIError, match="stored_has_path"):
        async with tenant_scope(factory, user) as tenant:
            await tenant.session.execute(
                update(MessageMedia)
                .where(MessageMedia.message_id == small.message_id)
                .values(status=MediaStatus.STORED)
            )


async def test_listener_lease_fencing(factory: SessionFactory) -> None:
    """ADR-0011: one owner per user; a process that lost its lease can write nothing."""
    store = _listener_store(factory)
    user = await _make_user(factory)
    source_id, chat = await _make_source(factory, user)

    token_a = await store.acquire(user, "proc-a", 30)
    assert token_a is not None
    assert await store.acquire(user, "proc-b", 30) is None  # held
    assert await store.renew(user, "proc-a", token_a, 30)
    assert not await store.renew(user, "proc-b", token_a, 30)
    stored = await store.record_new(user, token_a, source_id, _incoming(chat, 1))
    assert stored.outcome is IngestOutcome.STORED

    # proc-a stalls and its lease runs out; proc-b takes over with a higher token.
    assert await store.renew(user, "proc-a", token_a, 0)
    token_b = await store.acquire(user, "proc-b", 30)
    assert token_b == token_a + 1
    assert not await store.renew(user, "proc-a", token_a, 30)
    with pytest.raises(LeaseLostError):
        await store.record_new(user, token_a, source_id, _incoming(chat, 2))
    await store.release(user, "proc-a", token_a)  # a stale release changes nothing
    assert await store.renew(user, "proc-b", token_b, 30)

    # A released lease keeps its token, so the next owner never reuses an old one.
    await store.release(user, "proc-b", token_b)
    assert await store.acquire(user, "proc-a", 30) == token_b + 1


async def test_ingest_store_edit_delete(factory: SessionFactory) -> None:
    """FR-022..FR-027, DEC-01/02: idempotent storage, real edits only, soft deletes, outbox."""
    store = _listener_store(factory)
    user = await _make_user(factory)
    source_id, chat = await _make_source(factory, user, settings={"skip_forwards": True})
    token = await store.acquire(user, "proc", 30)
    assert token is not None
    [ref] = await store.active_sources(user)
    assert (ref.user_source_id, ref.tg_chat_id, ref.last_message_id) == (source_id, chat, 0)

    new = await store.record_new(user, token, source_id, _incoming(chat, 10, "Hello"))
    assert (new.outcome, new.version) == (IngestOutcome.STORED, 1)
    again = await store.record_new(user, token, source_id, _incoming(chat, 10, "Hello"))
    assert again.outcome is IngestOutcome.DUPLICATE
    forward = await store.record_new(
        user, token, source_id, _incoming(chat, 11, "fwd", is_forward=True)
    )
    assert (forward.outcome, forward.reason) == (IngestOutcome.FILTERED, FilterReason.FORWARD)
    empty = await store.record_new(user, token, source_id, _incoming(chat, 12, None))
    assert (empty.outcome, empty.reason) == (IngestOutcome.FILTERED, FilterReason.EMPTY)

    cosmetic = await store.record_edit(user, token, source_id, _incoming(chat, 10, "Hello  \n"))
    assert cosmetic.outcome is IngestOutcome.UNCHANGED
    edited = await store.record_edit(user, token, source_id, _incoming(chat, 10, "Hello, world"))
    assert (edited.outcome, edited.version) == (IngestOutcome.STORED, 2)
    unknown = await store.record_edit(user, token, source_id, _incoming(chat, 99))
    assert unknown.outcome is IngestOutcome.UNKNOWN

    [ref] = await store.active_sources(user)
    assert ref.last_message_id == 12  # filtered messages move the cursor as well

    assert await store.record_delete(user, token, source_id, [10, 404]) == 2  # both versions
    assert await store.record_delete(user, token, source_id, [10]) == 0

    async with system_scope(factory) as scope:
        jobs = (
            await scope.session.execute(
                select(OutboxJob.kind, OutboxJob.payload, OutboxJob.dedup_key)
                .where(OutboxJob.user_id == user)
                .order_by(OutboxJob.id)
            )
        ).all()
        versions = (
            await scope.session.execute(
                select(Message.version, Message.is_deleted)
                .where(Message.user_id == user)
                .order_by(Message.version)
            )
        ).all()
    assert [tuple(job) for job in jobs] == [
        (
            kinds.TRANSLATE_MESSAGE,
            {"message_id": new.message_id},
            kinds.dedup_key(kinds.TRANSLATE_MESSAGE, new.message_id or 0),
        ),
        (
            kinds.TRANSLATE_EDIT,
            {"message_id": edited.message_id},
            kinds.dedup_key(kinds.TRANSLATE_EDIT, edited.message_id or 0),
        ),
    ]
    assert [tuple(row) for row in versions] == [(1, True), (2, True)]

    # Another tenant cannot write into this source, even with a valid lease of its own.
    other = await _make_user(factory)
    other_token = await store.acquire(other, "proc", 30)
    assert other_token is not None
    foreign = await store.record_new(other, other_token, source_id, _incoming(chat, 50))
    assert foreign.outcome is IngestOutcome.INACTIVE

    # A paused source accepts nothing and is no longer listened to.
    await _pause_source(factory, user, source_id)
    paused = await store.record_new(user, token, source_id, _incoming(chat, 13))
    assert paused.outcome is IngestOutcome.INACTIVE
    assert await store.active_sources(user) == []


async def test_basic_group_delete_without_chat_id(factory: SessionFactory) -> None:
    """Telegram omits the chat for basic-group deletions; only group sources may match."""
    store = _listener_store(factory)
    user = await _make_user(factory)
    group_id, group_chat = await _make_source(factory, user, kind=ChatKind.GROUP)
    channel_id, channel_chat = await _make_source(factory, user)
    token = await store.acquire(user, "proc", 30)
    assert token is not None
    await store.record_new(user, token, group_id, _incoming(group_chat, 7))
    await store.record_new(user, token, channel_id, _incoming(channel_chat, 7))

    assert await store.record_delete(user, token, None, [7]) == 1
    async with system_scope(factory) as scope:
        rows = (
            await scope.session.execute(
                select(Message.user_source_id, Message.is_deleted).where(Message.user_id == user)
            )
        ).all()
    assert dict(rows) == {group_id: True, channel_id: False}


class _FakePublisher:
    def __init__(self) -> None:
        self.sent: list[tuple[str, int]] = []
        self.fail = False

    async def publish(self, kind: str, job_id: int) -> None:
        if self.fail:
            raise ConnectionError("broker unavailable")
        self.sent.append((kind, job_id))


async def _job(factory: SessionFactory, job_id: int) -> OutboxJob:
    async with system_scope(factory) as scope:
        job = await scope.session.get(OutboxJob, job_id)
        assert job is not None
        scope.session.expunge(job)
        return job


async def _make_job(factory: SessionFactory, store: DbListenerStore) -> int:
    user = await _make_user(factory)
    source_id, chat = await _make_source(factory, user)
    token = await store.acquire(user, "proc", 30)
    assert token is not None
    result = await store.record_new(user, token, source_id, _incoming(chat, 1))
    assert result.message_id is not None
    async with system_scope(factory) as scope:
        job_id = await scope.session.scalar(
            select(OutboxJob.id).where(
                OutboxJob.dedup_key == kinds.dedup_key(kinds.TRANSLATE_MESSAGE, result.message_id)
            )
        )
    assert job_id is not None
    return job_id


async def _make_due(factory: SessionFactory, job_id: int, **values: object) -> None:
    async with system_scope(factory) as scope:
        await scope.session.execute(
            update(OutboxJob).where(OutboxJob.id == job_id).values(**values)
        )


async def test_outbox_relay_retries_requeues_and_dead_letters(factory: SessionFactory) -> None:
    """ADR-0003, NFR-008..NFR-010: at-least-once delivery that survives broker trouble."""
    store = _listener_store(factory)
    job_id = await _make_job(factory, store)
    publisher = _FakePublisher()
    relay = OutboxRelay(
        factory, publisher, config=RelayConfig(batch=1000, ack_timeout_s=60, max_attempts=2)
    )

    # Broker down: the job stays pending, postponed; it is not an attempt.
    publisher.fail = True
    assert (await relay.run_once()).postponed >= 1
    job = await _job(factory, job_id)
    assert (job.status, job.attempts, job.last_error_code) == (
        OutboxStatus.PENDING, 0, "ConnectionError",
    )  # fmt: skip

    # Broker back: the job is published once and marked dispatched.
    publisher.fail = False
    await _make_due(factory, job_id, available_at=func.now())
    await relay.run_once()
    assert (kinds.TRANSLATE_MESSAGE, job_id) in publisher.sent
    job = await _job(factory, job_id)
    assert (job.status, job.attempts, job.last_error_code) == (OutboxStatus.DISPATCHED, 1, None)
    await relay.run_once()
    assert publisher.sent.count((kinds.TRANSLATE_MESSAGE, job_id)) == 1

    # Never acknowledged: requeued and published again ...
    await _make_due(factory, job_id, dispatched_at=text("now() - interval '1 hour'"))
    await relay.run_once()
    assert publisher.sent.count((kinds.TRANSLATE_MESSAGE, job_id)) == 2
    assert (await _job(factory, job_id)).attempts == 2

    # ... until max_attempts, then dead-lettered.
    await _make_due(factory, job_id, dispatched_at=text("now() - interval '1 hour'"))
    await relay.run_once()
    job = await _job(factory, job_id)
    assert (job.status, job.last_error_code) == (OutboxStatus.FAILED, "ack_timeout")
    assert publisher.sent.count((kinds.TRANSLATE_MESSAGE, job_id)) == 2


async def test_outbox_complete(factory: SessionFactory) -> None:
    store = _listener_store(factory)
    job_id = await _make_job(factory, store)
    async with system_scope(factory) as scope:
        assert not await OutboxRepository(scope).complete(job_id)  # not dispatched yet
    await OutboxRelay(factory, _FakePublisher(), config=RelayConfig(batch=1000)).run_once()
    async with system_scope(factory) as scope:
        assert await OutboxRepository(scope).complete(job_id)
    async with system_scope(factory) as scope:
        assert not await OutboxRepository(scope).complete(job_id)  # only once
    assert (await _job(factory, job_id)).status is OutboxStatus.DONE


async def test_shard_candidates(factory: SessionFactory) -> None:
    """Only active users with an active session and an active source are listened to."""
    ring = KeyRing({1: generate_key()})
    await _sync_keys(factory, ring)
    from polytranslate.telegram.session_store import DbSessionStore

    sessions = DbSessionStore(factory, SessionCipher(ring))

    async def user_with(*, session: bool, source: bool, paused: bool = False) -> int:
        user = await _make_user(factory)
        if source:
            source_id, _ = await _make_source(factory, user)
            if paused:
                await _pause_source(factory, user, source_id)
        if session:
            await sessions.save(user, "string-session-" + secrets.token_urlsafe(8), dc_id=2)
        return user

    ready = await user_with(session=True, source=True)
    excluded = {
        await user_with(session=False, source=True),
        await user_with(session=True, source=False),
        await user_with(session=True, source=True, paused=True),
    }
    store = _listener_store(factory)
    shards = [set(await store.candidates(index, 3)) for index in range(3)]
    assert ready in shards[ready % 3]
    assert sum(ready in shard for shard in shards) == 1  # exactly one shard serves a user
    assert not excluded & set().union(*shards)
    with pytest.raises(ValueError, match="shard_index"):
        await store.candidates(3, 3)


# --------------------------------------------------------------------------- real Redis
async def test_outbox_relay_publishes_to_real_redis(
    factory: SessionFactory, db_settings: Settings
) -> None:
    """The production publisher end to end: PostgreSQL outbox -> Taskiq -> Redis list.

    Uses its own queue name, so the real queue is never touched; the list is deleted afterwards.
    """
    from redis.asyncio import Redis

    from polytranslate.jobs.outbox import TaskiqPublisher, redis_broker

    url = db_settings.redis_url().get_secret_value()
    queue = "polytranslate-it-" + secrets.token_hex(4)
    broker = redis_broker(url, queue_name=queue)
    redis = Redis.from_url(url)
    store = _listener_store(factory)
    job_id = await _make_job(factory, store)
    try:
        await broker.startup()
        relay = OutboxRelay(factory, TaskiqPublisher(broker), config=RelayConfig(batch=1000))
        assert (await relay.run_once()).published >= 1
        assert (await _job(factory, job_id)).status is OutboxStatus.DISPATCHED

        messages = []
        while (raw := await redis.rpop(queue)) is not None:
            messages.append(json.loads(raw))
        mine = [m for m in messages if m["args"] == [job_id]]
        assert len(mine) == 1
        [message] = mine
        assert message["task_name"] == kinds.TRANSLATE_MESSAGE
        assert message["kwargs"] == {}
        # Only the row id travels through Redis: no text, no payload, no secrets (ADR-0003).
        assert "hello" not in json.dumps(message)
    finally:
        await redis.delete(queue)
        await redis.aclose()
        await broker.shutdown()


# --------------------------------------------------------------------------- translation (Phase 5)
async def _dispatched_job(
    factory: SessionFactory, store: DbListenerStore, user: int, message_id: int
) -> int:
    """Run the relay so the job is ``dispatched``, exactly as a worker would receive it."""
    await OutboxRelay(factory, _FakePublisher(), config=RelayConfig(batch=1000)).run_once()
    async with system_scope(factory) as scope:
        job_id = await scope.session.scalar(
            select(OutboxJob.id).where(
                OutboxJob.user_id == user,
                OutboxJob.dedup_key == kinds.dedup_key(kinds.TRANSLATE_MESSAGE, message_id),
            )
        )
    assert job_id is not None
    return job_id


async def test_translation_worker_with_database(factory: SessionFactory) -> None:  # noqa: PLR0915
    """FR-028..FR-035, DEC-03, DEC-05, NFR-009: per-language rows, usage, quota, idempotency."""
    from decimal import Decimal

    from polytranslate.db.models import (
        Translation,
        TranslationStatus,
        TranslationUsage,
        UserQuota,
        UserTargetLanguage,
    )
    from polytranslate.jobs.outcome import JobOutcome
    from polytranslate.translation.gateway import GatewayResult, TranslationGateway
    from polytranslate.translation.providers import MockProvider
    from polytranslate.translation.store import DbTranslationStore
    from polytranslate.translation.worker import TranslationWorker

    listener = _listener_store(factory)
    user = await _make_user(factory)
    other = await _make_user(factory)
    source_id, chat = await _make_source(factory, user)
    async with tenant_scope(factory, user) as tenant:
        await tenant.session.execute(
            insert(UserTargetLanguage),
            [
                {"user_id": user, "lang": "de", "position": 0},
                {"user_id": user, "lang": "fr", "position": 1},
            ],
        )
    token = await listener.acquire(user, "proc", 30)
    assert token is not None
    first = await listener.record_new(user, token, source_id, _incoming(chat, 1, "Hello"))
    assert first.message_id is not None
    job_id = await _dispatched_job(factory, listener, user, first.message_id)

    engine = MockProvider()
    store = DbTranslationStore(factory)
    worker = TranslationWorker(store, TranslationGateway([engine]))
    assert await worker.handle(job_id) is JobOutcome.DONE
    assert (await _job(factory, job_id)).status is OutboxStatus.DONE

    async with tenant_scope(factory, user) as tenant:
        rows = (
            await tenant.session.execute(
                select(Translation.target_lang, Translation.status, Translation.text)
                .where(Translation.message_id == first.message_id)
                .order_by(Translation.target_lang)
            )
        ).all()
        usage = (await tenant.session.scalars(select(TranslationUsage))).all()
    assert [tuple(r) for r in rows] == [
        ("de", TranslationStatus.DONE, "[de] Hello"),
        ("fr", TranslationStatus.DONE, "[fr] Hello"),
    ]
    assert sorted(u.target_lang for u in usage) == ["de", "fr"]
    assert {u.job_id for u in usage} == {job_id}
    assert len(engine.calls) == 2

    # At-least-once delivery: the same job again changes nothing and bills nothing.
    assert await worker.handle(job_id) is JobOutcome.ALREADY_FINISHED
    ctx = await store.load_context(
        user, first.message_id, now=datetime.now(UTC), shared_cache_enabled=True
    )
    assert ctx is not None
    assert ctx.finished_langs == {"de", "fr"}
    assert (ctx.usage.day_count, ctx.usage.month_count) == (2, 2)
    late = GatewayResult(
        text="other", provider="mock", model="echo", detected_source_lang=None,
        input_units=5, output_units=5, cost_usd=Decimal(0), cached=False,
    )  # fmt: skip
    await store.save_result(ctx, "de", late, job_id=job_id, record_usage=True)
    async with tenant_scope(factory, user) as tenant:
        count = await tenant.session.scalar(select(func.count()).select_from(TranslationUsage))
        kept = await tenant.session.scalar(
            select(Translation.text).where(
                Translation.message_id == first.message_id, Translation.target_lang == "de"
            )
        )
    assert (count, kept) == (2, "[de] Hello")  # a done row is final, never billed twice

    # RLS: another tenant sees neither the usage nor the message.
    async with tenant_scope(factory, other) as tenant:
        assert await tenant.session.scalar(select(func.count()).select_from(TranslationUsage)) == 0
    assert (
        await store.load_context(
            other, first.message_id, now=datetime.now(UTC), shared_cache_enabled=True
        )
        is None
    )

    # Per-user override (DEC-05): 3 translations a day; 2 used, so only one more language.
    async with tenant_scope(factory, user) as tenant:
        tenant.session.add(UserQuota(user_id=user, daily_count=3))
    second = await listener.record_new(user, token, source_id, _incoming(chat, 2, "Bye"))
    assert second.message_id is not None
    job2 = await _dispatched_job(factory, listener, user, second.message_id)
    assert await worker.handle(job2) is JobOutcome.DONE
    async with tenant_scope(factory, user) as tenant:
        statuses = dict(
            (
                await tenant.session.execute(
                    select(Translation.target_lang, Translation.error_code).where(
                        Translation.message_id == second.message_id
                    )
                )
            ).all()
        )
    assert statuses == {"de": None, "fr": "quota_daily_count"}
    async with tenant_scope(factory, user) as tenant:
        open_reservations = await tenant.session.scalar(
            select(func.count())
            .select_from(TranslationUsage)
            .where(TranslationUsage.reserved.is_(True))
        )
    assert open_reservations == 0  # S-11: every reservation was settled or released


async def test_quota_reservation_is_atomic(factory: SessionFactory) -> None:
    """S-11: parallel translators of one user cannot pass the same limit check together."""
    from datetime import timedelta
    from decimal import Decimal

    from polytranslate.db.models import TranslationUsage
    from polytranslate.translation.quota import QuotaLimits, QuotaState, UsageTotals
    from polytranslate.translation.store import DbTranslationStore
    from polytranslate.translation.worker import TranslationContext

    user = await _make_user(factory)
    store = DbTranslationStore(factory)
    ctx = TranslationContext(
        user_id=user, message_id=1, text="x", is_deleted=False, settings_version=1,
        source_lang=None, variant="standard", allow_third_party=False,
        cache_scope=f"user:{user}", target_langs=("de",), finished_langs=frozenset(),
        quota_override=QuotaLimits(), usage=UsageTotals(),
    )  # fmt: skip
    limits = QuotaLimits(daily_count=1, daily_usd=Decimal(1))
    now = datetime.now(UTC)

    async def reserve(job_id: int, lang: str, at: datetime = now) -> QuotaState:
        decision = await store.reserve_quota(
            ctx, lang, job_id=job_id, cost_usd=Decimal("0.5"), limits=limits,
            warn_ratio=Decimal("0.8"), now=at,
        )  # fmt: skip
        return decision.check.state

    # Many parallel reservations, one slot: exactly one wins.
    states = await asyncio.gather(*(reserve(1000 + i, "de") for i in range(8)))
    assert sum(s is not QuotaState.BLOCKED for s in states) == 1

    async def open_rows() -> int:
        async with tenant_scope(factory, user) as tenant:
            count = await tenant.session.scalar(
                select(func.count())
                .select_from(TranslationUsage)
                .where(TranslationUsage.reserved.is_(True))
            )
        return int(count or 0)

    assert await open_rows() == 1
    winner = 1000 + next(i for i, s in enumerate(states) if s is not QuotaState.BLOCKED)
    # A retry of the same job and language replaces its reservation instead of adding one.
    assert await reserve(winner, "de") is not QuotaState.BLOCKED
    assert await open_rows() == 1
    # Released: the slot is free again for another job.
    await store.release_quota(ctx, "de", job_id=winner)
    assert await open_rows() == 0
    # A reservation left behind by a dead worker stops counting after the TTL.
    assert await reserve(2000, "fr", at=now - timedelta(minutes=20)) is not QuotaState.BLOCKED
    assert await reserve(2001, "fr") is not QuotaState.BLOCKED


# --------------------------------------------------------------------------- delivery (Phase 6)
async def test_delivery_worker_with_database(factory: SessionFactory) -> None:  # noqa: PLR0915
    """ADR-0003, FR-016..FR-021, FR-037: a finished translation reaches every destination once."""
    from polytranslate.db.models import (
        BotStatus,
        Delivery,
        DeliveryStatus,
        ForumTopic,
        Translation,
        UserTargetLanguage,
    )
    from polytranslate.delivery.ratelimit import SendLimiter
    from polytranslate.delivery.store import DbDeliveryStore
    from polytranslate.delivery.worker import DeliveryWorker
    from polytranslate.jobs.outcome import JobOutcome
    from polytranslate.translation.gateway import TranslationGateway
    from polytranslate.translation.providers import MockProvider
    from polytranslate.translation.store import DbTranslationStore
    from polytranslate.translation.worker import TranslationWorker
    from tests.unit.test_delivery_worker import FakeBot

    listener = _listener_store(factory)
    user = await _make_user(factory)
    other = await _make_user(factory)
    source_id, chat = await _make_source(factory, user)
    forum_chat, plain_chat = -(10**12) - _new_tg_id(), -(10**12) - _new_tg_id()
    async with tenant_scope(factory, user) as tenant:
        tenant.session.add(UserTargetLanguage(user_id=user, lang="de", position=0))
        forum = DestinationGroup(
            user_id=user, tg_chat_id=forum_chat, title="Forum", is_forum=True,
            bot_status=BotStatus.OK, can_manage_topics=True,
        )  # fmt: skip
        plain = DestinationGroup(
            user_id=user, tg_chat_id=plain_chat, title="Plain", is_forum=False,
            bot_status=BotStatus.OK, can_manage_topics=False,
        )  # fmt: skip
        tenant.session.add_all([forum, plain])
        await tenant.session.flush()
        forum_id, plain_id = forum.id, plain.id

    token = await listener.acquire(user, "proc", 30)
    assert token is not None
    first = await listener.record_new(user, token, source_id, _incoming(chat, 9, "Hello"))
    assert first.message_id is not None
    translate_job = await _dispatched_job(factory, listener, user, first.message_id)
    translations = TranslationWorker(
        DbTranslationStore(factory), TranslationGateway([MockProvider()])
    )
    assert await translations.handle(translate_job) is JobOutcome.DONE

    # The translation queued exactly one delivery job in the same transaction.
    async with tenant_scope(factory, user) as tenant:
        translation_id = await tenant.session.scalar(
            select(Translation.id).where(
                Translation.message_id == first.message_id, Translation.target_lang == "de"
            )
        )
    assert translation_id is not None
    await OutboxRelay(factory, _FakePublisher(), config=RelayConfig(batch=1000)).run_once()
    async with system_scope(factory) as scope:
        jobs = (
            await scope.session.scalars(
                select(OutboxJob.id).where(
                    OutboxJob.user_id == user,
                    OutboxJob.dedup_key
                    == kinds.dedup_key(kinds.DELIVER_TRANSLATION, translation_id),
                )
            )
        ).all()
    assert len(jobs) == 1
    (job_id,) = jobs

    bot = FakeBot()
    store = DbDeliveryStore(factory)
    worker = DeliveryWorker(store, bot, SendLimiter())
    assert await worker.handle(job_id) is JobOutcome.DONE
    assert (await _job(factory, job_id)).status is OutboxStatus.DONE
    assert sorted(s.chat_id for s in bot.sent) == sorted([forum_chat, plain_chat])
    by_chat = {s.chat_id: s for s in bot.sent}
    assert by_chat[forum_chat].topic_id is not None  # forum: one topic for the source
    assert by_chat[plain_chat].topic_id is None
    assert all(s.text.startswith("[de]\n[de] Hello") for s in bot.sent)

    async with tenant_scope(factory, user) as tenant:
        topics = (await tenant.session.scalars(select(ForumTopic))).all()
        parts = (
            await tenant.session.execute(
                select(Delivery.destination_id, Delivery.part_no, Delivery.status)
                .where(Delivery.translation_id == translation_id)
                .order_by(Delivery.destination_id)
            )
        ).all()
    assert [(t.destination_id, t.user_source_id, t.tg_topic_id) for t in topics] == [
        (forum_id, source_id, by_chat[forum_chat].topic_id)
    ]
    assert [tuple(p) for p in parts] == [
        (forum_id, 1, DeliveryStatus.SENT),
        (plain_id, 1, DeliveryStatus.SENT),
    ]

    # At-least-once: a redelivered job sends nothing twice.
    assert await worker.handle(job_id) is JobOutcome.ALREADY_FINISHED
    ctx = await store.load_context(user, translation_id)
    assert ctx is not None
    assert {d.destination_id: d.finished_parts for d in ctx.destinations} == {
        forum_id: frozenset({1}),
        plain_id: frozenset({1}),
    }
    assert {d.destination_id: d.topic is not None for d in ctx.destinations} == {
        forum_id: True,
        plain_id: False,
    }
    await store.save_part(
        user, translation_id, plain_id, 1, status=DeliveryStatus.FAILED, error_code="late"
    )
    async with tenant_scope(factory, user) as tenant:
        kept = await tenant.session.scalar(
            select(Delivery.status).where(
                Delivery.translation_id == translation_id, Delivery.destination_id == plain_id
            )
        )
    assert kept is DeliveryStatus.SENT  # a sent part is final
    assert len(bot.sent) == 2

    # RLS: another tenant can neither read the translation nor touch the destination.
    assert await store.load_context(other, translation_id) is None
    assert not await store.update_destination(other, forum_id, bot_status=BotStatus.REMOVED)
    async with tenant_scope(factory, other) as tenant:
        assert await tenant.session.scalar(select(func.count()).select_from(Delivery)) == 0


# --------------------------------------------------------------------------- end to end (Phase 9)
async def test_end_to_end_text_and_media_flow(  # noqa: PLR0915
    factory: SessionFactory, tmp_path: Any
) -> None:
    """SRS section 14: listener -> outbox -> translation -> delivery, for text and for media.

    Only Telegram is faked; the database, the outbox relay and the media volume are real.
    """
    from pathlib import Path

    from polytranslate.db.engine import tenant_scope as scope_of
    from polytranslate.db.media import MediaRepository
    from polytranslate.db.models import BotStatus, Translation, UserTargetLanguage
    from polytranslate.delivery.ratelimit import SendLimiter
    from polytranslate.delivery.store import DbDeliveryStore
    from polytranslate.delivery.worker import DeliveryWorker
    from polytranslate.jobs.outcome import JobOutcome
    from polytranslate.media.storage import MediaStorage
    from polytranslate.translation.gateway import TranslationGateway
    from polytranslate.translation.providers import MockProvider
    from polytranslate.translation.store import DbTranslationStore
    from polytranslate.translation.worker import TranslationWorker
    from tests.unit.test_delivery_worker import FakeBot

    listener = DbListenerStore(
        factory, SessionCipher(KeyRing({1: generate_key()})), media_max_bytes=10 * MB
    )
    user = await _make_user(factory)
    source_id, chat = await _make_source(factory, user)
    dest_chat = -(10**12) - _new_tg_id()
    async with tenant_scope(factory, user) as tenant:
        tenant.session.add(UserTargetLanguage(user_id=user, lang="de", position=0))
        tenant.session.add(
            DestinationGroup(
                user_id=user, tg_chat_id=dest_chat, title="Dest", is_forum=False,
                bot_status=BotStatus.OK, can_manage_topics=False,
            )
        )  # fmt: skip
    token = await listener.acquire(user, "proc", 30)
    assert token is not None

    # 1. The listener stores a text message and a photo with a caption.
    text_msg = await listener.record_new(user, token, source_id, _incoming(chat, 1, "Hello"))
    photo = MediaInfo(
        kind=MediaKind.PHOTO,
        file_unique_id="photo:2",
        size_bytes=4,
        mime_type="image/jpeg",
        file_name=None,
    )
    media_msg = await listener.record_new(
        user, token, source_id, _incoming(chat, 2, "Look", has_media=True, media=photo)
    )
    assert text_msg.message_id is not None
    assert media_msg.message_id is not None

    # 2. The listener downloads the photo onto the media volume.
    storage = MediaStorage(Path(tmp_path))
    async with scope_of(factory, user) as tenant:
        repo = MediaRepository(tenant, lease_token=token)
        (pending,) = await repo.pending(10)

        async def chunks() -> AsyncIterator[bytes]:
            yield b"\xff\xd8\xff\xd9"

        relative = MediaStorage.relative_path(user, pending.media_id)
        size = await storage.write(relative, chunks(), max_bytes=10 * MB)
        assert await repo.stored(pending.media_id, path=relative, size_bytes=size, ttl_s=3600)

    # 3. The relay publishes the translate jobs; the translator finishes both.
    translator = TranslationWorker(
        DbTranslationStore(factory), TranslationGateway([MockProvider()])
    )
    for message_id in (text_msg.message_id, media_msg.message_id):
        job = await _dispatched_job(factory, listener, user, message_id)
        assert await translator.handle(job) is JobOutcome.DONE

    # 4. The relay publishes the delivery jobs; the deliverer posts both.
    await OutboxRelay(factory, _FakePublisher(), config=RelayConfig(batch=1000)).run_once()
    async with tenant_scope(factory, user) as tenant:
        translation_ids = dict(
            (
                await tenant.session.execute(
                    select(Translation.message_id, Translation.id).where(
                        Translation.target_lang == "de"
                    )
                )
            ).all()
        )
    bot = FakeBot()
    deliverer = DeliveryWorker(DbDeliveryStore(factory), bot, SendLimiter(), storage=storage)
    for message_id in (text_msg.message_id, media_msg.message_id):
        async with system_scope(factory) as scope:
            job_id = await scope.session.scalar(
                select(OutboxJob.id).where(
                    OutboxJob.user_id == user,
                    OutboxJob.dedup_key
                    == kinds.dedup_key(kinds.DELIVER_TRANSLATION, translation_ids[message_id]),
                )
            )
        assert job_id is not None
        assert await deliverer.handle(job_id) is JobOutcome.DONE
        assert (await _job(factory, job_id)).status is OutboxStatus.DONE

    # Text went out as a message, the photo as media with the translated caption.
    assert [s.chat_id for s in bot.sent] == [dest_chat]
    assert "[de] Hello" in bot.sent[0].text
    assert [m.chat_id for m in bot.media] == [dest_chat]
    assert len(bot.media[0].items) == 1
    assert bot.media[0].caption is not None
    assert "[de] Look" in bot.media[0].caption

    # Every job of this user ended done: nothing is stuck in the outbox.
    async with system_scope(factory) as scope:
        statuses = (
            await scope.session.scalars(select(OutboxJob.status).where(OutboxJob.user_id == user))
        ).all()
    assert statuses
    assert set(statuses) == {OutboxStatus.DONE}


# --------------------------------------------------------------------------- monitoring (Phase 9)
async def test_health_snapshot_counts(factory: SessionFactory) -> None:
    """SRS section 12: the counts behind outbox-status and the admin alerts.

    Other tests share this database, so every check compares against a baseline.
    """
    from datetime import timedelta

    from polytranslate.db.health import HealthRepository
    from polytranslate.domain.health import Thresholds

    th = Thresholds(stalled_after_s=600, recent_window_s=3600)

    async def snap() -> Any:
        async with system_scope(factory) as scope:
            return await HealthRepository(scope).snapshot(th)

    base = await snap()

    # An active user with a session and a source but no listener lease is "unserved".
    ring = KeyRing({1: generate_key()})
    await _sync_keys(factory, ring)
    user = await _make_user(factory)
    await _make_source(factory, user)
    async with tenant_scope(factory, user) as tenant:
        await SessionRepository(tenant, SessionCipher(ring)).store(b"session")
    assert (await snap()).unserved_users == base.unserved_users + 1
    store = _listener_store(factory)
    assert await store.acquire(user, "proc", 30) is not None
    assert (await snap()).unserved_users == base.unserved_users

    # A job dispatched long ago and never acknowledged is "stalled".
    job_id = await _make_job(factory, store)
    await _make_due(
        factory,
        job_id,
        status=OutboxStatus.DISPATCHED,
        dispatched_at=func.now() - timedelta(hours=1),
    )
    now = await snap()
    assert now.stalled_dispatched == base.stalled_dispatched + 1
    assert now.outbox.get("dispatched", 0) >= 1

    # A pending job that has been due for an hour shows as backlog.
    await _make_due(
        factory, job_id, status=OutboxStatus.PENDING, available_at=func.now() - timedelta(hours=1)
    )
    now = await snap()
    assert now.oldest_pending_s is not None
    assert now.oldest_pending_s >= 3500
    assert now.stalled_dispatched == base.stalled_dispatched

    # A dead-lettered job counts as a recent failure.
    await _make_due(factory, job_id, status=OutboxStatus.FAILED, available_at=func.now())
    now = await snap()
    assert now.failed_jobs_recent == base.failed_jobs_recent + 1
    assert set(now.outbox) <= {status.value for status in OutboxStatus}

    # Translations a quota limit stopped count their user once (DEC-05, quota alert).
    from polytranslate.db.models import Translation, TranslationStatus

    async with system_scope(factory) as scope:
        owner = await scope.session.scalar(select(OutboxJob.user_id).where(OutboxJob.id == job_id))
        assert owner is not None
        message_id = await scope.session.scalar(
            select(Message.id).where(Message.user_id == owner).limit(1)
        )
    assert message_id is not None
    async with tenant_scope(factory, owner) as tenant:
        for lang in ("de", "fr"):
            tenant.session.add(
                Translation(
                    user_id=owner, message_id=message_id, target_lang=lang, settings_version=1,
                    status=TranslationStatus.SKIPPED, error_code="quota_daily_usd",
                )
            )  # fmt: skip
    assert (await snap()).quota_blocked_users == base.quota_blocked_users + 1
