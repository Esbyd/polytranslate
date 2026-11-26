"""Listener (Phase 4): message text hash for edit detection and listener leases.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-26

* ``messages.text_hash``: SHA-256 of the normalised text. An edit event only creates a new
  message version when the hash changes (DEC-01, ADR-0011).
* ``listener_leases``: one row per user whose Telegram connection is owned by a listener
  process. ``token`` is a fencing token (ADR-0011). Tenant table: RLS + grants via
  :func:`polytranslate.db.rls.table_sql`.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from polytranslate.db import rls

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("messages", sa.Column("text_hash", sa.LargeBinary(), nullable=True))
    op.create_check_constraint(
        op.f("ck_messages_text_hash_length"),
        "messages",
        "text_hash IS NULL OR octet_length(text_hash) = 32",
    )
    op.create_table(
        "listener_leases",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("owner", sa.Text(), nullable=False),
        sa.Column("token", sa.BigInteger(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "acquired_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("token >= 1", name=op.f("ck_listener_leases_token_positive")),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_listener_leases_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_listener_leases")),
    )
    for table in rls.LATER_TABLES["0002"]:
        for statement in rls.table_sql(table):
            op.execute(statement)


def downgrade() -> None:
    # Policies and grants disappear together with the table.
    op.drop_table("listener_leases")
    op.drop_constraint(op.f("ck_messages_text_hash_length"), "messages", type_="check")
    op.drop_column("messages", "text_hash")
