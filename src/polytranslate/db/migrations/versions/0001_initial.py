"""Initial schema: users, keys, sessions, sources, destinations, pipeline, settings, outbox, audit.

Revision ID: 0001
Revises:
Create Date: 2026-11-24

FROZEN (ADR-0009): rendered once from the ORM metadata by tmp/render_initial_migration.py and
never regenerated. Schema changes go into new revisions.
New user-owned tables must also get RLS + grants: see polytranslate.db.rls.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from polytranslate.db import rls

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # telegram_sessions.id is allocated before insert (it is part of the AES-GCM AAD, ADR-0008),
    # so it uses a plain sequence instead of an identity column.
    op.execute("CREATE SEQUENCE telegram_sessions_id_seq AS bigint")

    op.create_table('audit_logs',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('actor_tg_id', sa.BigInteger(), nullable=False),
    sa.Column('action', sa.Text(), nullable=False),
    sa.Column('target_user_id', sa.BigInteger(), nullable=True),
    sa.Column('details', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_audit_logs'))
    )
    op.create_index('ix_audit_logs_created_at', 'audit_logs', ['created_at'], unique=False)
    op.create_table('encryption_keys',
    sa.Column('version', sa.Integer(), autoincrement=False, nullable=False),
    sa.Column('state', sa.Enum('active', 'retiring', 'retired', name='key_state', native_enum=False, create_constraint=True, length=32), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('retired_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint('version > 0', name=op.f('ck_encryption_keys_version_positive')),
    sa.PrimaryKeyConstraint('version', name=op.f('pk_encryption_keys'))
    )
    op.create_index('uq_encryption_keys_single_active', 'encryption_keys', ['state'], unique=True, postgresql_where=sa.text("state = 'active'"))
    op.create_table('source_chats',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('tg_chat_id', sa.BigInteger(), nullable=False),
    sa.Column('kind', sa.Enum('channel', 'supergroup', 'group', name='chat_kind', native_enum=False, create_constraint=True, length=32), nullable=False),
    sa.Column('title', sa.Text(), nullable=True),
    sa.Column('username', sa.Text(), nullable=True),
    sa.Column('is_protected', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_source_chats')),
    sa.UniqueConstraint('tg_chat_id', name=op.f('uq_source_chats_tg_chat_id'))
    )
    op.create_table('users',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('tg_user_id', sa.BigInteger(), nullable=False),
    sa.Column('username', sa.Text(), nullable=True),
    sa.Column('first_name', sa.Text(), nullable=True),
    sa.Column('language_code', sa.Text(), nullable=True),
    sa.Column('status', sa.Enum('active', 'suspended', 'deleted', name='user_status', native_enum=False, create_constraint=True, length=32), server_default='active', nullable=False),
    sa.Column('third_party_consent_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('tg_user_id > 0', name=op.f('ck_users_tg_user_id_positive')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_users')),
    sa.UniqueConstraint('tg_user_id', name=op.f('uq_users_tg_user_id'))
    )
    op.create_table('deletion_requests',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=True),
    sa.Column('tg_user_id', sa.BigInteger(), nullable=False),
    sa.Column('status', sa.Enum('pending', 'done', 'failed', name='deletion_status', native_enum=False, create_constraint=True, length=32), server_default='pending', nullable=False),
    sa.Column('requested_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_deletion_requests_user_id_users'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_deletion_requests'))
    )
    op.create_table('destination_groups',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('tg_chat_id', sa.BigInteger(), nullable=False),
    sa.Column('title', sa.Text(), nullable=True),
    sa.Column('is_forum', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('bot_status', sa.Enum('pending', 'ok', 'missing_rights', 'removed', name='bot_status', native_enum=False, create_constraint=True, length=32), server_default='pending', nullable=False),
    sa.Column('validated_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_destination_groups_user_id_users'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_destination_groups')),
    sa.UniqueConstraint('user_id', 'id', name=op.f('uq_destination_groups_user_id_id')),
    sa.UniqueConstraint('user_id', 'tg_chat_id', name=op.f('uq_destination_groups_user_id_tg_chat_id'))
    )
    op.create_table('job_outbox',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=True),
    sa.Column('kind', sa.Text(), nullable=False),
    sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('dedup_key', sa.Text(), nullable=False),
    sa.Column('status', sa.Enum('pending', 'dispatched', 'done', 'failed', name='outbox_status', native_enum=False, create_constraint=True, length=32), server_default='pending', nullable=False),
    sa.Column('attempts', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('available_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('dispatched_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_error_code', sa.Text(), nullable=True),
    sa.CheckConstraint('attempts >= 0', name=op.f('ck_job_outbox_attempts_non_negative')),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_job_outbox_user_id_users'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_job_outbox')),
    sa.UniqueConstraint('dedup_key', name=op.f('uq_job_outbox_dedup_key'))
    )
    op.create_index('ix_job_outbox_pending', 'job_outbox', ['available_at'], unique=False, postgresql_where=sa.text("status = 'pending'"))
    op.create_table('telegram_sessions',
    sa.Column('id', sa.BigInteger(), server_default=sa.text("nextval('telegram_sessions_id_seq')"), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('ciphertext', sa.LargeBinary(), nullable=False),
    sa.Column('key_version', sa.Integer(), nullable=False),
    sa.Column('status', sa.Enum('active', 'revoked', 'invalid', name='session_status', native_enum=False, create_constraint=True, length=32), server_default='active', nullable=False),
    sa.Column('dc_id', sa.SmallInteger(), nullable=True),
    sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("octet_length(ciphertext) >= 36 AND substring(ciphertext from 1 for 4) = '\\x50544531'::bytea AND ('x' || encode(substring(ciphertext from 5 for 4), 'hex'))::bit(32)::bigint = key_version", name=op.f('ck_telegram_sessions_ciphertext_header')),
    sa.ForeignKeyConstraint(['key_version'], ['encryption_keys.version'], name=op.f('fk_telegram_sessions_key_version_encryption_keys')),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_telegram_sessions_user_id_users'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_telegram_sessions')),
    sa.UniqueConstraint('user_id', 'id', name=op.f('uq_telegram_sessions_user_id_id'))
    )
    op.create_index('uq_telegram_sessions_one_active_per_user', 'telegram_sessions', ['user_id'], unique=True, postgresql_where=sa.text("status = 'active'"))
    op.execute("ALTER SEQUENCE telegram_sessions_id_seq OWNED BY telegram_sessions.id")
    op.create_table('user_settings',
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('settings_version', sa.Integer(), server_default=sa.text('1'), nullable=False),
    sa.Column('source_lang_hint', sa.Text(), nullable=True),
    sa.Column('quality_profile', sa.Text(), server_default=sa.text("'standard'"), nullable=False),
    sa.Column('private_policy', sa.Enum('self_hosted_only', 'any_provider', name='private_policy', native_enum=False, create_constraint=True, length=32), server_default='self_hosted_only', nullable=False),
    sa.Column('shared_cache', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('settings_version >= 1', name=op.f('ck_user_settings_settings_version_positive')),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_user_settings_user_id_users'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id', name=op.f('pk_user_settings'))
    )
    op.create_table('user_sources',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('source_chat_id', sa.BigInteger(), nullable=False),
    sa.Column('access_hash', sa.BigInteger(), nullable=True),
    sa.Column('is_active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('settings', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['source_chat_id'], ['source_chats.id'], name=op.f('fk_user_sources_source_chat_id_source_chats'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_user_sources_user_id_users'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_user_sources')),
    sa.UniqueConstraint('user_id', 'id', name=op.f('uq_user_sources_user_id_id')),
    sa.UniqueConstraint('user_id', 'source_chat_id', name=op.f('uq_user_sources_user_id_source_chat_id'))
    )
    op.create_table('user_target_languages',
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('lang', sa.Text(), nullable=False),
    sa.Column('position', sa.SmallInteger(), nullable=False),
    sa.CheckConstraint("lang ~ '^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$'", name=op.f('ck_user_target_languages_lang_format')),
    sa.CheckConstraint('position >= 0', name=op.f('ck_user_target_languages_position_non_negative')),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_user_target_languages_user_id_users'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id', 'lang', name=op.f('pk_user_target_languages')),
    sa.UniqueConstraint('user_id', 'position', name=op.f('uq_user_target_languages_user_id_position'))
    )
    op.create_table('forum_topics',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('destination_id', sa.BigInteger(), nullable=False),
    sa.Column('user_source_id', sa.BigInteger(), nullable=False),
    sa.Column('tg_topic_id', sa.BigInteger(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['user_id', 'destination_id'], ['destination_groups.user_id', 'destination_groups.id'], name=op.f('fk_forum_topics_user_id_destination_id_destination_groups'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id', 'user_source_id'], ['user_sources.user_id', 'user_sources.id'], name=op.f('fk_forum_topics_user_id_user_source_id_user_sources'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_forum_topics')),
    sa.UniqueConstraint('destination_id', 'user_source_id', name=op.f('uq_forum_topics_destination_id_user_source_id')),
    sa.UniqueConstraint('user_id', 'id', name=op.f('uq_forum_topics_user_id_id'))
    )
    op.create_table('messages',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('user_source_id', sa.BigInteger(), nullable=False),
    sa.Column('tg_message_id', sa.BigInteger(), nullable=False),
    sa.Column('version', sa.Integer(), server_default=sa.text('1'), nullable=False),
    sa.Column('grouped_id', sa.BigInteger(), nullable=True),
    sa.Column('text', sa.Text(), nullable=True),
    sa.Column('has_media', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('is_deleted', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('source_date', sa.DateTime(timezone=True), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('version >= 1', name=op.f('ck_messages_version_positive')),
    sa.ForeignKeyConstraint(['user_id', 'user_source_id'], ['user_sources.user_id', 'user_sources.id'], name=op.f('fk_messages_user_id_user_source_id_user_sources'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_messages')),
    sa.UniqueConstraint('user_id', 'id', name=op.f('uq_messages_user_id_id')),
    sa.UniqueConstraint('user_source_id', 'tg_message_id', 'version', name=op.f('uq_messages_user_source_id_tg_message_id_version'))
    )
    op.create_index('ix_messages_user_id_created_at', 'messages', ['user_id', 'created_at'], unique=False)
    op.create_table('source_cursors',
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('user_source_id', sa.BigInteger(), nullable=False),
    sa.Column('last_message_id', sa.BigInteger(), server_default=sa.text('0'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('last_message_id >= 0', name=op.f('ck_source_cursors_last_message_id_non_negative')),
    sa.ForeignKeyConstraint(['user_id', 'user_source_id'], ['user_sources.user_id', 'user_sources.id'], name=op.f('fk_source_cursors_user_id_user_source_id_user_sources'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id', 'user_source_id', name=op.f('pk_source_cursors'))
    )
    op.create_table('message_media',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('message_id', sa.BigInteger(), nullable=False),
    sa.Column('kind', sa.Text(), nullable=False),
    sa.Column('file_unique_id', sa.Text(), nullable=False),
    sa.Column('size_bytes', sa.BigInteger(), nullable=True),
    sa.Column('storage_path', sa.Text(), nullable=True),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('size_bytes IS NULL OR size_bytes >= 0', name=op.f('ck_message_media_size_non_negative')),
    sa.ForeignKeyConstraint(['user_id', 'message_id'], ['messages.user_id', 'messages.id'], name=op.f('fk_message_media_user_id_message_id_messages'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_message_media'))
    )
    op.create_table('translations',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('message_id', sa.BigInteger(), nullable=False),
    sa.Column('target_lang', sa.Text(), nullable=False),
    sa.Column('settings_version', sa.Integer(), nullable=False),
    sa.Column('provider', sa.Text(), nullable=True),
    sa.Column('model', sa.Text(), nullable=True),
    sa.Column('status', sa.Enum('pending', 'done', 'failed', 'skipped', name='translation_status', native_enum=False, create_constraint=True, length=32), server_default='pending', nullable=False),
    sa.Column('text', sa.Text(), nullable=True),
    sa.Column('error_code', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("target_lang ~ '^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$'", name=op.f('ck_translations_target_lang_format')),
    sa.ForeignKeyConstraint(['user_id', 'message_id'], ['messages.user_id', 'messages.id'], name=op.f('fk_translations_user_id_message_id_messages'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_translations')),
    sa.UniqueConstraint('message_id', 'target_lang', 'settings_version', name=op.f('uq_translations_message_id_target_lang_settings_version')),
    sa.UniqueConstraint('user_id', 'id', name=op.f('uq_translations_user_id_id'))
    )
    op.create_table('deliveries',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('translation_id', sa.BigInteger(), nullable=False),
    sa.Column('destination_id', sa.BigInteger(), nullable=False),
    sa.Column('part_no', sa.SmallInteger(), server_default=sa.text('1'), nullable=False),
    sa.Column('status', sa.Enum('pending', 'sent', 'failed', 'skipped', name='delivery_status', native_enum=False, create_constraint=True, length=32), server_default='pending', nullable=False),
    sa.Column('attempts', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('tg_message_id', sa.BigInteger(), nullable=True),
    sa.Column('last_error_code', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('attempts >= 0', name=op.f('ck_deliveries_attempts_non_negative')),
    sa.CheckConstraint('part_no >= 1', name=op.f('ck_deliveries_part_no_positive')),
    sa.ForeignKeyConstraint(['user_id', 'destination_id'], ['destination_groups.user_id', 'destination_groups.id'], name=op.f('fk_deliveries_user_id_destination_id_destination_groups'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id', 'translation_id'], ['translations.user_id', 'translations.id'], name=op.f('fk_deliveries_user_id_translation_id_translations'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_deliveries')),
    sa.UniqueConstraint('translation_id', 'destination_id', 'part_no', name=op.f('uq_deliveries_translation_id_destination_id_part_no'))
    )

    # Role, helper functions, grants, RLS policies and the audit_logs append-only trigger.
    for statement in rls.setup_sql():
        op.execute(statement)


def downgrade() -> None:
    # Policies and the audit trigger depend on the helper functions, so the tables go first;
    # dropping a table removes its policies, triggers and owned sequence.
    op.drop_table('deliveries')
    op.drop_table('translations')
    op.drop_table('message_media')
    op.drop_table('source_cursors')
    op.drop_table('messages')
    op.drop_table('forum_topics')
    op.drop_table('user_target_languages')
    op.drop_table('user_sources')
    op.drop_table('user_settings')
    op.drop_table('telegram_sessions')
    op.drop_table('job_outbox')
    op.drop_table('destination_groups')
    op.drop_table('deletion_requests')
    op.drop_table('users')
    op.drop_table('source_chats')
    op.drop_table('encryption_keys')
    op.drop_table('audit_logs')
    op.execute("DROP SEQUENCE IF EXISTS telegram_sessions_id_seq")

    for statement in rls.teardown_sql():
        op.execute(statement)
