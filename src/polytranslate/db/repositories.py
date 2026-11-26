"""Tenant-scoped repositories (ADR-0009).

A tenant repository can only be built from a :class:`~polytranslate.db.engine.Tenant`, so there is
no way to call it without an owner. Every query filters on ``user_id`` explicitly (first line of
defence); RLS enforces the same rule in PostgreSQL (second line). Rows of other users are
reported as :class:`~polytranslate.core.errors.NotFoundError`.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from polytranslate.db.engine import SystemScope, Tenant
from polytranslate.db.models import (
    LANG_RE,
    TELEGRAM_SESSION_ID_SEQ,
    ChatKind,
    DestinationGroup,
    EncryptionKey,
    KeyState,
    SessionStatus,
    SourceChat,
    TelegramSession,
    User,
    UserSource,
    UserTargetLanguage,
)
from polytranslate.security.crypto import SessionCipher, key_version_of, session_context
from polytranslate.security.ownership import ensure_owned


# --------------------------------------------------------------------------- system scope
class UserDirectory:
    """Cross-tenant user lookups (bot login flow, admin). System scope only."""

    def __init__(self, scope: SystemScope) -> None:
        self._s = scope.session

    async def get_or_create(self, tg_user_id: int, *, username: str | None = None) -> User:
        stmt = (
            pg_insert(User)
            .values(tg_user_id=tg_user_id, username=username)
            .on_conflict_do_nothing(index_elements=[User.tg_user_id])
        )
        await self._s.execute(stmt)
        user = await self._s.scalar(select(User).where(User.tg_user_id == tg_user_id))
        assert user is not None  # noqa: S101 - just inserted or already present
        return user


class KeyRegistry:
    """Mirrors key ring versions into ``encryption_keys`` (metadata only)."""

    def __init__(self, scope: SystemScope) -> None:
        self._s = scope.session

    async def sync(self, versions: Sequence[int], active: int) -> None:
        for version in versions:
            await self._s.execute(
                pg_insert(EncryptionKey)
                .values(version=version, state=KeyState.RETIRING)
                .on_conflict_do_nothing(index_elements=[EncryptionKey.version])
            )
        # Demote first so the single-active partial unique index is never violated.
        await self._s.execute(
            update(EncryptionKey)
            .where(EncryptionKey.state == KeyState.ACTIVE, EncryptionKey.version != active)
            .values(state=KeyState.RETIRING)
        )
        await self._s.execute(
            update(EncryptionKey)
            .where(EncryptionKey.version == active)
            .values(state=KeyState.ACTIVE, retired_at=None)
        )


async def rotate_sessions(scope: SystemScope, cipher: SessionCipher, *, batch: int = 100) -> int:
    """Re-encrypt up to ``batch`` sessions that use an old key version; returns how many."""
    rows = (
        await scope.session.scalars(
            select(TelegramSession)
            .where(TelegramSession.key_version != cipher.active_version)
            .order_by(TelegramSession.id)
            .limit(batch)
            .with_for_update(skip_locked=True)
        )
    ).all()
    for row in rows:
        context = session_context(session_id=row.id, user_id=row.user_id)
        row.ciphertext = cipher.rotate(row.ciphertext, context=context)
        row.key_version = key_version_of(row.ciphertext)
    await scope.session.flush()
    return len(rows)


# --------------------------------------------------------------------------- tenant scope
class _TenantRepo:
    def __init__(self, tenant: Tenant) -> None:
        self._s = tenant.session
        self._uid = tenant.user_id


class SessionRepository(_TenantRepo):
    """Encrypted Telethon sessions. Plaintext only ever exists in this process's memory."""

    def __init__(self, tenant: Tenant, cipher: SessionCipher) -> None:
        super().__init__(tenant)
        self._cipher = cipher

    async def store(self, plaintext: bytes, *, dc_id: int | None = None) -> int:
        """Revoke any active session, then save a new one; returns its id."""
        await self.revoke_active()
        # The id is allocated first because it is part of the AES-GCM associated data.
        session_id = await self._s.scalar(select(TELEGRAM_SESSION_ID_SEQ.next_value()))
        if not isinstance(session_id, int):
            raise TypeError("sequence telegram_sessions_id_seq returned no integer")
        context = session_context(session_id=session_id, user_id=self._uid)
        blob = self._cipher.encrypt(plaintext, context=context)
        self._s.add(
            TelegramSession(
                id=session_id,
                user_id=self._uid,
                ciphertext=blob,
                key_version=key_version_of(blob),
                dc_id=dc_id,
            )
        )
        await self._s.flush()
        return session_id

    async def load_active(self) -> bytes | None:
        row = await self._s.scalar(
            select(TelegramSession).where(
                TelegramSession.user_id == self._uid,
                TelegramSession.status == SessionStatus.ACTIVE,
            )
        )
        if row is None:
            return None
        context = session_context(session_id=row.id, user_id=self._uid)
        return self._cipher.decrypt(row.ciphertext, context=context)

    async def revoke_active(self) -> int:
        result = await self._s.execute(
            update(TelegramSession)
            .where(
                TelegramSession.user_id == self._uid,
                TelegramSession.status == SessionStatus.ACTIVE,
            )
            .values(status=SessionStatus.REVOKED, revoked_at=datetime.now(UTC))
        )
        return int(getattr(result, "rowcount", 0) or 0)

    async def mark_invalid(self) -> int:
        """Telegram rejected the active session (FR-009 "needs re-login")."""
        result = await self._s.execute(
            update(TelegramSession)
            .where(
                TelegramSession.user_id == self._uid,
                TelegramSession.status == SessionStatus.ACTIVE,
            )
            .values(status=SessionStatus.INVALID, revoked_at=datetime.now(UTC))
        )
        return int(getattr(result, "rowcount", 0) or 0)

    async def needs_relogin(self) -> bool:
        """True when there is no active session but an invalidated one exists."""
        statuses = set(
            (
                await self._s.scalars(
                    select(TelegramSession.status).where(TelegramSession.user_id == self._uid)
                )
            ).all()
        )
        return SessionStatus.ACTIVE not in statuses and SessionStatus.INVALID in statuses

    async def purge(self) -> int:
        """FR-008: delete every stored session of this user, ciphertext included."""
        result = await self._s.execute(
            delete(TelegramSession).where(TelegramSession.user_id == self._uid)
        )
        return int(getattr(result, "rowcount", 0) or 0)


class SourceCatalog:
    """Global, non-sensitive catalogue of Telegram chats (``source_chats`` has no RLS)."""

    def __init__(self, session_owner: Tenant | SystemScope) -> None:
        self._s = session_owner.session

    async def upsert(
        self,
        tg_chat_id: int,
        *,
        kind: ChatKind,
        title: str | None,
        username: str | None,
        is_protected: bool = False,
    ) -> SourceChat:
        values = pg_insert(SourceChat).values(
            tg_chat_id=tg_chat_id,
            kind=kind,
            title=title,
            username=username,
            is_protected=is_protected,
        )
        stmt = values.on_conflict_do_update(
            index_elements=[SourceChat.tg_chat_id],
            set_={
                "kind": values.excluded.kind,
                "title": values.excluded.title,
                "username": values.excluded.username,
                "is_protected": values.excluded.is_protected,
                "updated_at": func.now(),
            },
        ).returning(SourceChat)
        chat = await self._s.scalar(stmt, execution_options={"populate_existing": True})
        assert chat is not None  # noqa: S101 - RETURNING of an upsert always yields a row
        return chat


class SourceRepository(_TenantRepo):
    async def enable(self, chat: SourceChat, *, access_hash: int | None = None) -> UserSource:
        """FR-011 / FR-014: idempotent. Re-adding an existing source re-activates it."""
        values = pg_insert(UserSource).values(
            user_id=self._uid, source_chat_id=chat.id, access_hash=access_hash
        )
        stmt = values.on_conflict_do_update(
            index_elements=[UserSource.user_id, UserSource.source_chat_id],
            set_={
                "is_active": True,
                "access_hash": func.coalesce(values.excluded.access_hash, UserSource.access_hash),
                "updated_at": func.now(),
            },
        ).returning(UserSource)
        source = await self._s.scalar(stmt, execution_options={"populate_existing": True})
        assert source is not None  # noqa: S101 - RETURNING of an upsert always yields a row
        return source

    async def remove(self, source_id: int) -> None:
        """FR-012: stop and forget a source. Its messages, cursor and topics go with it."""
        source = await self.get(source_id)
        await self._s.delete(source)
        await self._s.flush()

    async def add(self, chat: SourceChat, *, access_hash: int | None = None) -> UserSource:
        source = UserSource(user_id=self._uid, source_chat_id=chat.id, access_hash=access_hash)
        self._s.add(source)
        await self._s.flush()
        return source

    async def get(self, source_id: int) -> UserSource:
        row = await self._s.scalar(
            select(UserSource).where(UserSource.id == source_id, UserSource.user_id == self._uid)
        )
        return ensure_owned(row, user_id=self._uid, what="source")

    async def list(self) -> Sequence[UserSource]:
        return (
            await self._s.scalars(
                select(UserSource).where(UserSource.user_id == self._uid).order_by(UserSource.id)
            )
        ).all()

    async def set_active(self, source_id: int, *, active: bool) -> None:
        source = await self.get(source_id)
        source.is_active = active
        await self._s.flush()


class DestinationRepository(_TenantRepo):
    async def add(self, tg_chat_id: int, *, title: str | None, is_forum: bool) -> DestinationGroup:
        dest = DestinationGroup(
            user_id=self._uid, tg_chat_id=tg_chat_id, title=title, is_forum=is_forum
        )
        self._s.add(dest)
        await self._s.flush()
        return dest

    async def get(self, destination_id: int) -> DestinationGroup:
        row = await self._s.scalar(
            select(DestinationGroup).where(
                DestinationGroup.id == destination_id, DestinationGroup.user_id == self._uid
            )
        )
        return ensure_owned(row, user_id=self._uid, what="destination")


class TargetLanguageRepository(_TenantRepo):
    async def replace(self, langs: Sequence[str]) -> None:
        cleaned = list(dict.fromkeys(lang.strip() for lang in langs))
        bad = [lang for lang in cleaned if not LANG_RE.fullmatch(lang)]
        if bad:
            raise ValueError(f"invalid language code(s): {', '.join(bad)}")
        existing = await self._s.scalars(
            select(UserTargetLanguage).where(UserTargetLanguage.user_id == self._uid)
        )
        for row in existing:
            await self._s.delete(row)
        await self._s.flush()
        self._s.add_all(
            UserTargetLanguage(user_id=self._uid, lang=lang, position=pos)
            for pos, lang in enumerate(cleaned)
        )
        await self._s.flush()

    async def list(self) -> list[str]:
        rows = await self._s.scalars(
            select(UserTargetLanguage.lang)
            .where(UserTargetLanguage.user_id == self._uid)
            .order_by(UserTargetLanguage.position)
        )
        return list(rows)
