"""Database integration tests: migrations, tenant isolation (RLS) and key rotation (ADR-0008/9).

They run against a throw-away database next to the real one, so the dev data is never touched::

    docker compose -f compose.yaml -f compose.dev.yaml run --rm -e PT_INTEGRATION=1 tools \
        pytest -m integration
"""

from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import AsyncIterator, Iterator
from typing import Final

import asyncpg
import pytest
from sqlalchemy import func, insert, select, text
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
from polytranslate.db.models import DestinationGroup, SessionStatus, TelegramSession, User
from polytranslate.db.repositories import (
    DestinationRepository,
    KeyRegistry,
    SessionRepository,
    UserDirectory,
    rotate_sessions,
)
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
    engine = create_engine(settings, poolclass=NullPool)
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
