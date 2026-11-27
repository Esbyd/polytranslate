"""PostgreSQL implementation of :class:`~polytranslate.listener.worker.ListenerStore`.

Every call is its own short transaction: system scope for leases and shard scans, tenant scope
(RLS limited to one user) for everything that touches the user's data.
"""

from __future__ import annotations

from collections.abc import Sequence

from polytranslate.db.engine import SessionFactory, Tenant, system_scope, tenant_scope
from polytranslate.db.media import MediaRepository
from polytranslate.db.models import MediaStatus
from polytranslate.db.pipeline import (
    IngestRepository,
    IngestResult,
    LeaseRepository,
    ShardDirectory,
)
from polytranslate.domain.media import BOT_UPLOAD_MAX_BYTES, MediaJob
from polytranslate.listener.events import IncomingMessage, SourceRef
from polytranslate.security.crypto import SessionCipher
from polytranslate.telegram.session_store import DbSessionStore


class DbListenerStore:
    def __init__(
        self,
        factory: SessionFactory,
        cipher: SessionCipher,
        *,
        media_max_bytes: int = BOT_UPLOAD_MAX_BYTES,
    ) -> None:
        self._factory = factory
        self._sessions = DbSessionStore(factory, cipher)
        self._media_max_bytes = media_max_bytes

    def _ingest(self, tenant: Tenant, token: int) -> IngestRepository:
        return IngestRepository(tenant, lease_token=token, media_max_bytes=self._media_max_bytes)

    # ------------------------------------------------------------------ leases (system)
    async def acquire(self, user_id: int, owner: str, ttl_s: float) -> int | None:
        async with system_scope(self._factory) as scope:
            return await LeaseRepository(scope).acquire(user_id, owner, ttl_s)

    async def renew(self, user_id: int, owner: str, token: int, ttl_s: float) -> bool:
        async with system_scope(self._factory) as scope:
            return await LeaseRepository(scope).renew(user_id, owner, token, ttl_s)

    async def release(self, user_id: int, owner: str, token: int) -> None:
        async with system_scope(self._factory) as scope:
            await LeaseRepository(scope).release(user_id, owner, token)

    async def candidates(self, shard_index: int, shard_count: int) -> list[int]:
        async with system_scope(self._factory) as scope:
            return await ShardDirectory(scope).candidates(shard_index, shard_count)

    # ------------------------------------------------------------------ sessions (tenant)
    async def load_session(self, user_id: int) -> str | None:
        return await self._sessions.load(user_id)

    async def mark_invalid(self, user_id: int) -> None:
        await self._sessions.mark_invalid(user_id)

    # ------------------------------------------------------------------ ingestion (tenant)
    async def active_sources(self, user_id: int) -> list[SourceRef]:
        async with tenant_scope(self._factory, user_id) as tenant:
            return await IngestRepository(tenant, lease_token=0).active_sources()

    async def record_new(
        self, user_id: int, token: int, source_id: int, message: IncomingMessage
    ) -> IngestResult:
        async with tenant_scope(self._factory, user_id) as tenant:
            return await self._ingest(tenant, token).record_new(source_id, message)

    async def record_edit(
        self, user_id: int, token: int, source_id: int, message: IncomingMessage
    ) -> IngestResult:
        async with tenant_scope(self._factory, user_id) as tenant:
            return await self._ingest(tenant, token).record_edit(source_id, message)

    async def record_delete(
        self, user_id: int, token: int, source_id: int | None, message_ids: Sequence[int]
    ) -> int:
        async with tenant_scope(self._factory, user_id) as tenant:
            return await self._ingest(tenant, token).record_delete(source_id, message_ids)

    # ------------------------------------------------------------------ media (tenant)
    async def pending_media(self, user_id: int, limit: int) -> list[MediaJob]:
        async with tenant_scope(self._factory, user_id) as tenant:
            return await MediaRepository(tenant, lease_token=0).pending(limit)

    async def media_stored(
        self, user_id: int, token: int, media_id: int, *, path: str, size_bytes: int, ttl_s: int
    ) -> bool:
        async with tenant_scope(self._factory, user_id) as tenant:
            return await MediaRepository(tenant, lease_token=token).stored(
                media_id, path=path, size_bytes=size_bytes, ttl_s=ttl_s
            )

    async def media_failed(
        self, user_id: int, token: int, media_id: int, code: str, *, status: MediaStatus | None
    ) -> None:
        async with tenant_scope(self._factory, user_id) as tenant:
            await MediaRepository(tenant, lease_token=token).failed(media_id, code, status=status)
