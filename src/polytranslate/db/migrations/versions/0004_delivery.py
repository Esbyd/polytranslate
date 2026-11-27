"""Delivery (Phase 6): forum topic rights and names, delivery tracking.

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-27

* ``destination_groups.can_manage_topics``: the bot may create/rename topics (FR-018, FR-019).
  Without it a forum group gets plain sends into its General topic (DEC-06).
* ``forum_topics.name`` / ``updated_at``: the name last set on Telegram, so a renamed source
  renames its topic (FR-021).
* ``deliveries.tg_topic_id`` / ``sent_at`` and the new ``retrying`` status (FR-039).

No new tables: RLS and grants of the touched tables come from revision 0001.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STATUS_CK = "ck_deliveries_delivery_status"
_OLD_STATUSES = ("pending", "sent", "failed", "skipped")
_NEW_STATUSES = ("pending", "retrying", "sent", "failed", "skipped")


def _status_check(values: Sequence[str]) -> str:
    # Built only from the constants above, never from input.
    return "status IN (" + ", ".join(f"'{value}'" for value in values) + ")"


def _replace_status_check(values: Sequence[str]) -> None:
    op.drop_constraint(op.f(_STATUS_CK), "deliveries", type_="check")
    op.create_check_constraint(op.f(_STATUS_CK), "deliveries", _status_check(values))


def upgrade() -> None:
    op.add_column(
        "destination_groups",
        sa.Column("can_manage_topics", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column("forum_topics", sa.Column("name", sa.Text(), nullable=True))
    op.add_column(
        "forum_topics",
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
            nullable=False,
        ),
    )  # fmt: skip
    op.add_column("deliveries", sa.Column("tg_topic_id", sa.BigInteger(), nullable=True))
    op.add_column("deliveries", sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True))
    _replace_status_check(_NEW_STATUSES)


def downgrade() -> None:
    # FORCE ROW LEVEL SECURITY applies to the owner too: switch to system scope for the UPDATE.
    op.execute("SELECT set_config('app.system', 'on', true)")
    op.execute("UPDATE deliveries SET status = 'pending' WHERE status = 'retrying'")
    _replace_status_check(_OLD_STATUSES)
    op.drop_column("deliveries", "sent_at")
    op.drop_column("deliveries", "tg_topic_id")
    op.drop_column("forum_topics", "updated_at")
    op.drop_column("forum_topics", "name")
    op.drop_column("destination_groups", "can_manage_topics")
