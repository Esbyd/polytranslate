"""Alembic environment (async, asyncpg).

The database URL is taken from :class:`~polytranslate.core.config.Settings` at run time and passed
straight to the engine. It is never written into the Alembic config: ConfigParser would mangle the
``%`` in URL-quoted passwords, and the URL would end up in ``alembic.ini`` or in logs.
"""

from __future__ import annotations

import asyncio
from typing import Final

from alembic import context
from sqlalchemy import Connection, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from polytranslate.core.config import get_settings
from polytranslate.db import (
    login_role,
    models,  # noqa: F401 - registers every table on the metadata
)
from polytranslate.db.base import Base

# Serialises concurrent `migrate` runs (e.g. several containers starting at once).
_MIGRATION_LOCK_ID: Final = 0x50545F4D49475241  # "PT_MIGRA"

target_metadata = Base.metadata


def _run(connection: Connection) -> None:
    connection.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": _MIGRATION_LOCK_ID})
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        transaction_per_migration=False,
    )
    with context.begin_transaction():
        context.run_migrations()
        _sync_runtime_login(connection)


def _sync_runtime_login(connection: Connection) -> None:
    """Create/refresh the services' runtime login (db/login_role.py) in the same transaction.

    Skipped when no runtime secret is configured (dev fallback to the owner login) or when the
    application role is gone (downgraded to base).
    """
    settings = get_settings()
    if settings.postgres_app_pw is None:
        return
    if connection.execute(text(login_role.app_role_exists_sql())).scalar() is None:
        return
    statements = login_role.sync_statements(settings.postgres_app_user, settings.postgres_app_pw)
    try:
        for statement in statements:
            # Driver-level SQL: text() would read the ":" in the SCRAM verifier as bind markers.
            connection.exec_driver_sql(statement)
    except SQLAlchemyError as exc:
        # The statement holds the password verifier: never let it reach logs or tracebacks.
        raise RuntimeError(
            f"could not create/update the runtime login ({type(exc).__name__})"
        ) from None


async def _run_online() -> None:
    url = get_settings().postgres_dsn("postgresql+asyncpg").get_secret_value()
    engine = create_async_engine(url, poolclass=NullPool, hide_parameters=True)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(_run)
            await connection.commit()
    finally:
        await engine.dispose()


if context.is_offline_mode():
    raise SystemExit("offline (--sql) migrations are not supported; run against a database")

asyncio.run(_run_online())
