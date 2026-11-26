"""Database-backed :class:`~polytranslate.telegram.auth.SessionStore` (FR-007, ADR-0008).

Each call opens its own tenant transaction, so RLS limits it to the given user. The Telethon
session string is encrypted with AES-256-GCM before it leaves this process; the plaintext only
exists in memory while a client is using it.
"""

from __future__ import annotations

from polytranslate.db.engine import SessionFactory, tenant_scope
from polytranslate.db.repositories import SessionRepository
from polytranslate.security.crypto import SessionCipher


class DbSessionStore:
    def __init__(self, factory: SessionFactory, cipher: SessionCipher) -> None:
        self._factory = factory
        self._cipher = cipher

    async def save(self, user_id: int, session: str, *, dc_id: int | None) -> None:
        async with tenant_scope(self._factory, user_id) as tenant:
            await SessionRepository(tenant, self._cipher).store(
                session.encode("utf-8"), dc_id=dc_id
            )

    async def load(self, user_id: int) -> str | None:
        async with tenant_scope(self._factory, user_id) as tenant:
            plaintext = await SessionRepository(tenant, self._cipher).load_active()
        return None if plaintext is None else plaintext.decode("utf-8")

    async def purge(self, user_id: int) -> bool:
        async with tenant_scope(self._factory, user_id) as tenant:
            return await SessionRepository(tenant, self._cipher).purge() > 0

    async def mark_invalid(self, user_id: int) -> None:
        async with tenant_scope(self._factory, user_id) as tenant:
            await SessionRepository(tenant, self._cipher).mark_invalid()

    async def needs_relogin(self, user_id: int) -> bool:
        async with tenant_scope(self._factory, user_id) as tenant:
            return await SessionRepository(tenant, self._cipher).needs_relogin()
