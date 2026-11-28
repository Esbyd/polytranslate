"""Async engine and the two transaction scopes: tenant and system (ADR-0009).

There is no "plain" session for application code: every unit of work is either

* ``tenant_scope(factory, user_id)`` - RLS limits it to one user's rows, or
* ``system_scope(factory)``          - cross-tenant work (listener, relay, admin, key rotation).

Both run inside one transaction and switch to the non-owner application role first.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.ext.asyncio import create_async_engine as _create_async_engine

from polytranslate.core.config import Settings
from polytranslate.db.rls import APP_ROLE

SessionFactory = async_sessionmaker[AsyncSession]

_SET_ROLE = text(f"SET LOCAL ROLE {APP_ROLE}")


def create_engine(settings: Settings, *, owner: bool = False, **kwargs: Any) -> AsyncEngine:
    """Engine for the configured database. Bind parameters never appear in exceptions.

    Services connect with the runtime login (db/login_role.py); ``owner=True`` is for admin
    paths and tests that must bypass the application role on purpose.
    """
    options: dict[str, Any] = {"pool_pre_ping": True, "hide_parameters": True}
    options.update(kwargs)
    login = settings.postgres_dsn if owner else settings.app_dsn
    dsn = login("postgresql+asyncpg").get_secret_value()
    return _create_async_engine(dsn, **options)


def create_session_factory(engine: AsyncEngine) -> SessionFactory:
    return async_sessionmaker(engine, expire_on_commit=False)


@dataclass(frozen=True, slots=True)
class Tenant:
    """A transaction restricted to one user's data."""

    session: AsyncSession
    user_id: int


@dataclass(frozen=True, slots=True)
class SystemScope:
    """A cross-tenant transaction. Use only in trusted background code paths."""

    session: AsyncSession


@asynccontextmanager
async def tenant_scope(factory: SessionFactory, user_id: int) -> AsyncIterator[Tenant]:
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
        raise ValueError("user_id must be a positive integer")
    async with factory() as session, session.begin():
        await session.execute(_SET_ROLE)
        await session.execute(select(func.set_config("app.user_id", str(user_id), True)))
        yield Tenant(session=session, user_id=user_id)


@asynccontextmanager
async def system_scope(factory: SessionFactory) -> AsyncIterator[SystemScope]:
    async with factory() as session, session.begin():
        await session.execute(_SET_ROLE)
        await session.execute(select(func.set_config("app.system", "on", True)))
        yield SystemScope(session=session)
