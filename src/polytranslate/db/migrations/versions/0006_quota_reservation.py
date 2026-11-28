"""Quota reservation (Phase 9, S-11): ``translation_usage.reserved``.

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-28

Before an engine is called, the worker reserves the estimated cost as a ``reserved`` usage row,
checked and written while the owner's ``users`` row is locked. Parallel translators of the same
user therefore see each other's reservations and cannot overspend a daily or monthly limit
together. After the call the reservation is replaced by the real usage row, or deleted when the
call failed.

* ``reserved``: true while the row only holds an estimate.
* A partial unique index allows one open reservation per job and language; a retry of the same
  job replaces its own stale reservation instead of counting it twice.

No new tables: RLS and grants of ``translation_usage`` come from revision 0003.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "translation_usage"
_INDEX = "uq_translation_usage_reservation"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column("reserved", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.create_index(
        _INDEX,
        _TABLE,
        ["job_id", "target_lang"],
        unique=True,
        postgresql_where=sa.text("reserved"),
    )


def downgrade() -> None:
    # Open reservations are estimates only; without the column they would look like real usage.
    op.execute("DELETE FROM translation_usage WHERE reserved")
    op.drop_index(_INDEX, table_name=_TABLE)
    op.drop_column(_TABLE, "reserved")
