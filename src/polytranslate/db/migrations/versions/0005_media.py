"""Media (Phase 8): status and metadata of ``message_media``.

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-27

* ``status`` (pending, stored, deleted, skipped, failed) and ``error_code``: why a media item
  is not reposted (too large, protected source; FR-036, P0-08) or why it failed (FR-038).
* ``mime_type`` / ``file_name``: needed to send documents and videos with the right type.
* ``updated_at``: when the status last changed.
* One media item per message version (Telegram allows one; albums are several messages).
* A stored file must have a path and an expiry; a partial index on ``expires_at`` serves the
  TTL cleanup of files still on disk (DEC-04, NFR-015).

No new tables: RLS and grants of ``message_media`` come from revision 0001.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "message_media"
_STATUSES = ("pending", "stored", "deleted", "skipped", "failed")
_KINDS = ("photo", "video", "document")


def _in(column: str, values: Sequence[str]) -> str:
    # Built only from the constants above, never from input.
    return f"{column} IN (" + ", ".join(f"'{value}'" for value in values) + ")"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column("status", sa.String(32), server_default="pending", nullable=False),
    )
    op.add_column(_TABLE, sa.Column("mime_type", sa.Text(), nullable=True))
    op.add_column(_TABLE, sa.Column("file_name", sa.Text(), nullable=True))
    op.add_column(_TABLE, sa.Column("error_code", sa.Text(), nullable=True))
    op.add_column(
        _TABLE, sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False)
    )
    op.create_check_constraint(
        op.f("ck_message_media_attempts_non_negative"), _TABLE, "attempts >= 0"
    )
    op.add_column(
        _TABLE,
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
            nullable=False,
        ),
    )  # fmt: skip
    op.create_check_constraint(
        op.f("ck_message_media_media_status"), _TABLE, _in("status", _STATUSES)
    )
    op.create_check_constraint(op.f("ck_message_media_kind_known"), _TABLE, _in("kind", _KINDS))
    op.create_check_constraint(
        op.f("ck_message_media_stored_has_path"),
        _TABLE,
        "status <> 'stored' OR (storage_path IS NOT NULL AND expires_at IS NOT NULL)",
    )
    op.create_unique_constraint(op.f("uq_message_media_message_id"), _TABLE, ["message_id"])
    op.create_unique_constraint(op.f("uq_message_media_user_id_id"), _TABLE, ["user_id", "id"])
    op.create_index(
        "ix_message_media_expires_at",
        _TABLE,
        ["expires_at"],
        unique=False,
        postgresql_where=sa.text("storage_path IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_message_media_expires_at", table_name=_TABLE)
    op.drop_constraint(op.f("uq_message_media_user_id_id"), _TABLE, type_="unique")
    op.drop_constraint(op.f("uq_message_media_message_id"), _TABLE, type_="unique")
    op.drop_constraint(op.f("ck_message_media_stored_has_path"), _TABLE, type_="check")
    op.drop_constraint(op.f("ck_message_media_kind_known"), _TABLE, type_="check")
    op.drop_constraint(op.f("ck_message_media_media_status"), _TABLE, type_="check")
    op.drop_column(_TABLE, "updated_at")
    op.drop_constraint(op.f("ck_message_media_attempts_non_negative"), _TABLE, type_="check")
    op.drop_column(_TABLE, "attempts")
    op.drop_column(_TABLE, "error_code")
    op.drop_column(_TABLE, "file_name")
    op.drop_column(_TABLE, "mime_type")
    op.drop_column(_TABLE, "status")
