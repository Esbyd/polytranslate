"""ORM models: the Phase 2 schema (ADR-0009).

Tenant isolation rules:
* every user-owned table has ``user_id NOT NULL`` (``job_outbox`` / ``deletion_requests`` allow
  NULL for system rows; those are only visible in system scope);
* child tables reference their parent through a composite FK ``(user_id, parent_id)``, so a row can
  never point at another tenant's parent;
* PostgreSQL row-level security (see :mod:`polytranslate.db.rls`) is a second line of defence.

Usage and quota tables arrived with the translation gateway (Phase 5, revision 0003). Prices are
configuration (ADR-0012); each usage row stores the cost computed at the time of the call.
"""

from __future__ import annotations

import enum
import re
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    Sequence,
    SmallInteger,
    UniqueConstraint,
    false,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from polytranslate.db.base import Base, TimestampMixin, str_enum

LANG_REGEX: Final = r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$"
LANG_RE: Final = re.compile(LANG_REGEX)


def _lang_check(column: str) -> CheckConstraint:
    return CheckConstraint(f"{column} ~ '{LANG_REGEX}'", name=f"{column}_format")


def _identity_pk() -> Mapped[int]:
    return mapped_column(BigInteger, Identity(always=False), primary_key=True)


# --------------------------------------------------------------------------- enums
class UserStatus(enum.StrEnum):
    ACTIVE = "active"
    SUSPENDED = "suspended"
    DELETED = "deleted"


class KeyState(enum.StrEnum):
    ACTIVE = "active"  # encrypts new data
    RETIRING = "retiring"  # decrypt only, rows still being re-encrypted
    RETIRED = "retired"  # no row uses it; may be removed from the key ring


class SessionStatus(enum.StrEnum):
    ACTIVE = "active"
    REVOKED = "revoked"
    INVALID = "invalid"


class ChatKind(enum.StrEnum):
    CHANNEL = "channel"
    SUPERGROUP = "supergroup"
    GROUP = "group"


class BotStatus(enum.StrEnum):
    PENDING = "pending"
    OK = "ok"
    MISSING_RIGHTS = "missing_rights"
    REMOVED = "removed"


class TranslationStatus(enum.StrEnum):
    PENDING = "pending"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


class DeliveryStatus(enum.StrEnum):
    PENDING = "pending"
    RETRYING = "retrying"  # a temporary error; the job will try again (FR-039, revision 0004)
    SENT = "sent"
    FAILED = "failed"
    SKIPPED = "skipped"


class MediaStatus(enum.StrEnum):
    """Life of one media item (FR-036, DEC-04, revision 0005)."""

    PENDING = "pending"  # allowed, not downloaded yet
    STORED = "stored"  # downloaded to temporary storage (``storage_path``)
    DELETED = "deleted"  # the temporary file is gone (delivered or expired, DEC-04)
    SKIPPED = "skipped"  # never downloaded; the reason is in ``error_code``
    FAILED = "failed"  # download or upload failed for good


class OutboxStatus(enum.StrEnum):
    PENDING = "pending"
    DISPATCHED = "dispatched"
    DONE = "done"
    FAILED = "failed"


class DeletionStatus(enum.StrEnum):
    PENDING = "pending"
    DONE = "done"
    FAILED = "failed"


class PrivatePolicy(enum.StrEnum):
    SELF_HOSTED_ONLY = "self_hosted_only"  # default until the user consents (C-9)
    ANY_PROVIDER = "any_provider"


# --------------------------------------------------------------------------- users & keys
class User(TimestampMixin, Base):
    __tablename__ = "users"

    id: Mapped[int] = _identity_pk()
    tg_user_id: Mapped[int] = mapped_column(unique=True)
    username: Mapped[str | None]
    first_name: Mapped[str | None]
    language_code: Mapped[str | None]
    status: Mapped[UserStatus] = mapped_column(
        str_enum(UserStatus, "user_status"), server_default=UserStatus.ACTIVE.value
    )
    third_party_consent_at: Mapped[datetime | None]

    __table_args__ = (CheckConstraint("tg_user_id > 0", name="tg_user_id_positive"),)


class EncryptionKey(Base):
    """Key ring metadata only - never key material (ADR-0008)."""

    __tablename__ = "encryption_keys"

    version: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    state: Mapped[KeyState] = mapped_column(str_enum(KeyState, "key_state"))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    retired_at: Mapped[datetime | None]

    __table_args__ = (
        CheckConstraint("version > 0", name="version_positive"),
        Index(
            "uq_encryption_keys_single_active",
            "state",
            unique=True,
            postgresql_where=text("state = 'active'"),
        ),
    )


TELEGRAM_SESSION_ID_SEQ: Final = Sequence("telegram_sessions_id_seq", metadata=Base.metadata)


class TelegramSession(TimestampMixin, Base):
    """Encrypted Telethon session. The id comes from the sequence *before* insert because it is
    part of the AES-GCM associated data."""

    __tablename__ = "telegram_sessions"

    id: Mapped[int] = mapped_column(
        BigInteger,
        TELEGRAM_SESSION_ID_SEQ,
        primary_key=True,
        server_default=TELEGRAM_SESSION_ID_SEQ.next_value(),
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    key_version: Mapped[int] = mapped_column(Integer, ForeignKey("encryption_keys.version"))
    status: Mapped[SessionStatus] = mapped_column(
        str_enum(SessionStatus, "session_status"), server_default=SessionStatus.ACTIVE.value
    )
    dc_id: Mapped[int | None] = mapped_column(SmallInteger)
    revoked_at: Mapped[datetime | None]

    __table_args__ = (
        UniqueConstraint("user_id", "id"),
        Index(
            "uq_telegram_sessions_one_active_per_user",
            "user_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        # The key_version column must mirror the authenticated envelope header (b"PTE1" || u32).
        CheckConstraint(
            "octet_length(ciphertext) >= 36"
            " AND substring(ciphertext from 1 for 4) = '\\x50544531'::bytea"
            " AND ('x' || encode(substring(ciphertext from 5 for 4), 'hex'))::bit(32)::bigint"
            " = key_version",
            name="ciphertext_header",
        ),
    )


# --------------------------------------------------------------------------- sources
class SourceChat(TimestampMixin, Base):
    """Global catalogue of Telegram chats. Account-specific data lives in ``user_sources``."""

    __tablename__ = "source_chats"

    id: Mapped[int] = _identity_pk()
    tg_chat_id: Mapped[int] = mapped_column(unique=True)
    kind: Mapped[ChatKind] = mapped_column(str_enum(ChatKind, "chat_kind"))
    title: Mapped[str | None]
    username: Mapped[str | None]
    is_protected: Mapped[bool] = mapped_column(server_default=text("false"))


class UserSource(TimestampMixin, Base):
    __tablename__ = "user_sources"

    id: Mapped[int] = _identity_pk()
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    source_chat_id: Mapped[int] = mapped_column(ForeignKey("source_chats.id", ondelete="RESTRICT"))
    access_hash: Mapped[int | None]  # depends on the user's account, so it is tenant data
    is_active: Mapped[bool] = mapped_column(server_default=text("true"))
    settings: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))

    __table_args__ = (
        UniqueConstraint("user_id", "source_chat_id"),
        UniqueConstraint("user_id", "id"),
    )


class SourceCursor(Base):
    """Last seen message per source, for backfill after a restart."""

    __tablename__ = "source_cursors"

    user_id: Mapped[int] = mapped_column(primary_key=True)
    user_source_id: Mapped[int] = mapped_column(primary_key=True)
    last_message_id: Mapped[int] = mapped_column(server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "user_source_id"],
            ["user_sources.user_id", "user_sources.id"],
            ondelete="CASCADE",
        ),
        CheckConstraint("last_message_id >= 0", name="last_message_id_non_negative"),
    )


# --------------------------------------------------------------------------- destinations
class DestinationGroup(TimestampMixin, Base):
    __tablename__ = "destination_groups"

    id: Mapped[int] = _identity_pk()
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    tg_chat_id: Mapped[int]
    title: Mapped[str | None]
    is_forum: Mapped[bool] = mapped_column(server_default=text("false"))
    # The bot may create and rename topics (FR-019); without it a forum gets plain sends.
    can_manage_topics: Mapped[bool] = mapped_column(server_default=text("false"))
    bot_status: Mapped[BotStatus] = mapped_column(
        str_enum(BotStatus, "bot_status"), server_default=BotStatus.PENDING.value
    )
    validated_at: Mapped[datetime | None]

    __table_args__ = (
        UniqueConstraint("user_id", "tg_chat_id"),
        UniqueConstraint("user_id", "id"),
    )


class ForumTopic(Base):
    """One topic per (destination, source) - P0-02."""

    __tablename__ = "forum_topics"

    id: Mapped[int] = _identity_pk()
    user_id: Mapped[int]
    destination_id: Mapped[int]
    user_source_id: Mapped[int]
    tg_topic_id: Mapped[int]
    name: Mapped[str | None]  # last name set on Telegram, for renames (FR-021, revision 0004)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "destination_id"],
            ["destination_groups.user_id", "destination_groups.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["user_id", "user_source_id"],
            ["user_sources.user_id", "user_sources.id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint("destination_id", "user_source_id"),
        UniqueConstraint("user_id", "id"),
    )


# --------------------------------------------------------------------------- pipeline
class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = _identity_pk()
    user_id: Mapped[int]
    user_source_id: Mapped[int]
    tg_message_id: Mapped[int]
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))  # edits (DEC-01)
    grouped_id: Mapped[int | None]  # albums
    # The ``text`` attribute shadows sqlalchemy.text inside this class body, hence false().
    text: Mapped[str | None]
    # SHA-256 of the normalised text; an edit counts only when it changes (DEC-01, ADR-0011).
    text_hash: Mapped[bytes | None] = mapped_column(LargeBinary)
    has_media: Mapped[bool] = mapped_column(server_default=false())
    is_deleted: Mapped[bool] = mapped_column(server_default=false())
    source_date: Mapped[datetime]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "user_source_id"],
            ["user_sources.user_id", "user_sources.id"],
            ondelete="CASCADE",
        ),
        # Idempotency key (Phase 0 report section 5).
        UniqueConstraint("user_source_id", "tg_message_id", "version"),
        UniqueConstraint("user_id", "id"),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint(
            "text_hash IS NULL OR octet_length(text_hash) = 32", name="text_hash_length"
        ),
        Index("ix_messages_user_id_created_at", "user_id", "created_at"),  # TTL cleanup
    )


class MessageMedia(Base):
    """Metadata of the one media item of a message version (FR-036).

    Telegram puts at most one media item in a message; an album is several messages that share
    ``messages.grouped_id``. The file itself lives in temporary storage only between download
    and delivery (``storage_path``, ``expires_at``; DEC-04). Columns from ``status`` on arrived
    with revision 0005.
    """

    __tablename__ = "message_media"

    id: Mapped[int] = _identity_pk()
    user_id: Mapped[int]
    message_id: Mapped[int]
    kind: Mapped[str]  # polytranslate.domain.media.MediaKind
    file_unique_id: Mapped[str]
    size_bytes: Mapped[int | None]
    storage_path: Mapped[str | None]
    expires_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    status: Mapped[MediaStatus] = mapped_column(
        str_enum(MediaStatus, "media_status"), server_default=MediaStatus.PENDING.value
    )
    mime_type: Mapped[str | None]
    file_name: Mapped[str | None]
    error_code: Mapped[str | None]  # MediaSkip value or a download/upload error code
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))  # downloads tried
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "message_id"],
            ["messages.user_id", "messages.id"],
            ondelete="CASCADE",
        ),
        CheckConstraint("size_bytes IS NULL OR size_bytes >= 0", name="size_non_negative"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        CheckConstraint("kind IN ('photo', 'video', 'document')", name="kind_known"),
        # A stored file must say where it is and when it expires.
        CheckConstraint(
            "status <> 'stored' OR (storage_path IS NOT NULL AND expires_at IS NOT NULL)",
            name="stored_has_path",
        ),
        UniqueConstraint("message_id"),  # one media item per message version
        UniqueConstraint("user_id", "id"),
        # TTL cleanup scans files that are still on disk (DEC-04).
        Index(
            "ix_message_media_expires_at",
            "expires_at",
            postgresql_where=text("storage_path IS NOT NULL"),
        ),
    )


class Translation(TimestampMixin, Base):
    __tablename__ = "translations"

    id: Mapped[int] = _identity_pk()
    user_id: Mapped[int]
    message_id: Mapped[int]
    target_lang: Mapped[str]
    settings_version: Mapped[int] = mapped_column(Integer)
    provider: Mapped[str | None]
    model: Mapped[str | None]
    status: Mapped[TranslationStatus] = mapped_column(
        str_enum(TranslationStatus, "translation_status"),
        server_default=TranslationStatus.PENDING.value,
    )
    text: Mapped[str | None]
    error_code: Mapped[str | None]

    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "message_id"],
            ["messages.user_id", "messages.id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint("message_id", "target_lang", "settings_version"),
        UniqueConstraint("user_id", "id"),
        _lang_check("target_lang"),
    )


class Delivery(TimestampMixin, Base):
    __tablename__ = "deliveries"

    id: Mapped[int] = _identity_pk()
    user_id: Mapped[int]
    translation_id: Mapped[int]
    destination_id: Mapped[int]
    part_no: Mapped[int] = mapped_column(SmallInteger, server_default=text("1"))
    status: Mapped[DeliveryStatus] = mapped_column(
        str_enum(DeliveryStatus, "delivery_status"), server_default=DeliveryStatus.PENDING.value
    )
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    tg_message_id: Mapped[int | None]
    tg_topic_id: Mapped[int | None]  # forum topic the part went to (revision 0004)
    last_error_code: Mapped[str | None]
    sent_at: Mapped[datetime | None]

    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "translation_id"],
            ["translations.user_id", "translations.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["user_id", "destination_id"],
            ["destination_groups.user_id", "destination_groups.id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint("translation_id", "destination_id", "part_no"),
        CheckConstraint("part_no >= 1", name="part_no_positive"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
    )


# --------------------------------------------------------------------------- settings
class UserSettings(Base):
    __tablename__ = "user_settings"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    # Bumped on every change that affects translation output (part of the idempotency key).
    settings_version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    source_lang_hint: Mapped[str | None]
    quality_profile: Mapped[str] = mapped_column(server_default=text("'standard'"))
    private_policy: Mapped[PrivatePolicy] = mapped_column(
        str_enum(PrivatePolicy, "private_policy"),
        server_default=PrivatePolicy.SELF_HOSTED_ONLY.value,
    )
    shared_cache: Mapped[bool] = mapped_column(server_default=text("true"))
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())

    __table_args__ = (CheckConstraint("settings_version >= 1", name="settings_version_positive"),)


class UserTargetLanguage(Base):
    """Several target languages per user (DEC-03)."""

    __tablename__ = "user_target_languages"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    lang: Mapped[str] = mapped_column(primary_key=True)
    position: Mapped[int] = mapped_column(SmallInteger)

    __table_args__ = (
        UniqueConstraint("user_id", "position"),
        CheckConstraint("position >= 0", name="position_non_negative"),
        _lang_check("lang"),
    )


# --------------------------------------------------------------------------- usage & quotas
USD = Numeric(18, 9)  # USD; fine enough for per-character prices


class TranslationUsage(Base):
    """One row per translation attempt that produced output (SRS section 10, DEC-05).

    Never holds text. ``cached`` rows cost nothing but count towards the translation limit.
    """

    __tablename__ = "translation_usage"

    id: Mapped[int] = _identity_pk()
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    # No FKs on purpose: messages, translations and jobs are cleaned up by TTL long before
    # the month ends, but the month's usage must stay complete for the quota.
    translation_id: Mapped[int | None]
    job_id: Mapped[int | None]
    provider: Mapped[str]
    model: Mapped[str]
    target_lang: Mapped[str]
    input_units: Mapped[int] = mapped_column(server_default=text("0"))
    output_units: Mapped[int] = mapped_column(server_default=text("0"))
    cost_usd: Mapped[Decimal] = mapped_column(USD, server_default=text("0"))
    cached: Mapped[bool] = mapped_column(server_default=false())
    # Phase 9 (S-11): an estimate held while the engine runs; replaced by the real row after.
    reserved: Mapped[bool] = mapped_column(server_default=false())
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        CheckConstraint("input_units >= 0", name="input_units_non_negative"),
        CheckConstraint("output_units >= 0", name="output_units_non_negative"),
        CheckConstraint("cost_usd >= 0", name="cost_non_negative"),
        _lang_check("target_lang"),
        Index("ix_translation_usage_user_id_created_at", "user_id", "created_at"),
        Index(
            "uq_translation_usage_reservation",
            "job_id",
            "target_lang",
            unique=True,
            postgresql_where=text("reserved"),
        ),
    )


class UserQuota(Base):
    """Per-user overrides of the default limits (DEC-05, P0-03). NULL: keep the default."""

    __tablename__ = "user_quotas"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    daily_count: Mapped[int | None]
    monthly_count: Mapped[int | None]
    daily_usd: Mapped[Decimal | None] = mapped_column(USD)
    monthly_usd: Mapped[Decimal | None] = mapped_column(USD)
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint(
            "coalesce(daily_count, 0) >= 0 AND coalesce(monthly_count, 0) >= 0"
            " AND coalesce(daily_usd, 0) >= 0 AND coalesce(monthly_usd, 0) >= 0",
            name="limits_non_negative",
        ),
    )


# --------------------------------------------------------------------------- infrastructure
class OutboxJob(Base):
    """Durable jobs, relayed to Taskiq (ADR-0003). Payloads must never contain secrets."""

    __tablename__ = "job_outbox"

    id: Mapped[int] = _identity_pk()
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[str]
    payload: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    dedup_key: Mapped[str] = mapped_column(unique=True)
    status: Mapped[OutboxStatus] = mapped_column(
        str_enum(OutboxStatus, "outbox_status"), server_default=OutboxStatus.PENDING.value
    )
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    available_at: Mapped[datetime] = mapped_column(server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    dispatched_at: Mapped[datetime | None]
    last_error_code: Mapped[str | None]

    __table_args__ = (
        Index(
            "ix_job_outbox_pending",
            "available_at",
            postgresql_where=text("status = 'pending'"),
        ),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
    )


class ListenerLease(Base):
    """Which listener process owns a user's Telegram connection (ADR-0011).

    ``token`` is a fencing token: it grows on every takeover, so a process that has lost its
    lease can no longer renew or release it. Times are always the database clock (``now()``).
    """

    __tablename__ = "listener_leases"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    owner: Mapped[str]
    token: Mapped[int]
    expires_at: Mapped[datetime]
    acquired_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (CheckConstraint("token >= 1", name="token_positive"),)


class AuditLog(Base):
    """Append-only (UPDATE/DELETE are blocked by a trigger). No FK: survives user deletion."""

    __tablename__ = "audit_logs"

    id: Mapped[int] = _identity_pk()
    actor_tg_id: Mapped[int]
    action: Mapped[str]
    target_user_id: Mapped[int | None]
    details: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (Index("ix_audit_logs_created_at", "created_at"),)


class DeletionRequest(Base):
    """FR-046. ``user_id`` becomes NULL once the user is deleted; ``tg_user_id`` remains."""

    __tablename__ = "deletion_requests"

    id: Mapped[int] = _identity_pk()
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    tg_user_id: Mapped[int]
    status: Mapped[DeletionStatus] = mapped_column(
        str_enum(DeletionStatus, "deletion_status"), server_default=DeletionStatus.PENDING.value
    )
    requested_at: Mapped[datetime] = mapped_column(server_default=func.now())
    completed_at: Mapped[datetime | None]
