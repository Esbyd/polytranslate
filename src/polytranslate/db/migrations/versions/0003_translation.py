"""Translation gateway (Phase 5): usage records and per-user quota overrides.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-26

* ``translation_usage``: one row per produced translation (provider, model, units, cost, job id,
  time). Never holds text (SRS section 10). No FKs to messages/translations/jobs: those are
  cleaned up by TTL, but a month's usage must stay complete for the quota (DEC-05).
* ``user_quotas``: per-user overrides of the configured default limits (P0-03).

Both are tenant tables: RLS + grants via :func:`polytranslate.db.rls.table_sql`.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from polytranslate.db import rls

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LANG_REGEX = r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$"


def upgrade() -> None:
    op.create_table(
        "translation_usage",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("translation_id", sa.BigInteger(), nullable=True),
        sa.Column("job_id", sa.BigInteger(), nullable=True),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("target_lang", sa.Text(), nullable=False),
        sa.Column("input_units", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("output_units", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("cost_usd", sa.Numeric(18, 9), server_default=sa.text("0"), nullable=False),
        sa.Column("cached", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("input_units >= 0", name=op.f("ck_translation_usage_input_units_non_negative")),
        sa.CheckConstraint("output_units >= 0", name=op.f("ck_translation_usage_output_units_non_negative")),
        sa.CheckConstraint("cost_usd >= 0", name=op.f("ck_translation_usage_cost_non_negative")),
        sa.CheckConstraint(f"target_lang ~ '{LANG_REGEX}'", name=op.f("ck_translation_usage_target_lang_format")),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name=op.f("fk_translation_usage_user_id_users"), ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_translation_usage")),
    )
    op.create_index(
        "ix_translation_usage_user_id_created_at",
        "translation_usage",
        ["user_id", "created_at"],
        unique=False,
    )
    op.create_table(
        "user_quotas",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("daily_count", sa.BigInteger(), nullable=True),
        sa.Column("monthly_count", sa.BigInteger(), nullable=True),
        sa.Column("daily_usd", sa.Numeric(18, 9), nullable=True),
        sa.Column("monthly_usd", sa.Numeric(18, 9), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "coalesce(daily_count, 0) >= 0 AND coalesce(monthly_count, 0) >= 0"
            " AND coalesce(daily_usd, 0) >= 0 AND coalesce(monthly_usd, 0) >= 0",
            name=op.f("ck_user_quotas_limits_non_negative"),
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name=op.f("fk_user_quotas_user_id_users"), ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_user_quotas")),
    )
    for table in rls.LATER_TABLES["0003"]:
        for statement in rls.table_sql(table):
            op.execute(statement)


def downgrade() -> None:
    # Policies and grants disappear together with the tables.
    op.drop_table("user_quotas")
    op.drop_index("ix_translation_usage_user_id_created_at", table_name="translation_usage")
    op.drop_table("translation_usage")
