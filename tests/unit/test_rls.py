"""Static checks that every table is covered by the tenant-isolation rules (ADR-0009)."""

from __future__ import annotations

import re
from typing import cast

import pytest

from polytranslate.core.errors import NotFoundError
from polytranslate.db import migrate, models, rls
from polytranslate.db.base import Base
from polytranslate.db.engine import SessionFactory, tenant_scope
from polytranslate.security.ownership import ensure_owned

ALL_TABLES = set(Base.metadata.tables)
PROTECTED = (*rls.TENANT_TABLES, *rls.SYSTEM_TABLES)


def test_every_table_has_exactly_one_isolation_class() -> None:
    classified = [*rls.TENANT_TABLES, *rls.SYSTEM_TABLES, *rls.GLOBAL_TABLES]
    assert len(classified) == len(set(classified))
    assert set(classified) == ALL_TABLES


@pytest.mark.parametrize("table", sorted(rls.TENANT_TABLES))
def test_tenant_tables_have_owner_column_and_policies(table: str) -> None:
    owner = rls.TENANT_TABLES[table]
    assert owner in Base.metadata.tables[table].c
    sql = "\n".join(rls.enable_rls_sql(table))
    assert f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY" in sql
    assert f"{owner} = app_current_user_id()" in sql
    assert "WITH CHECK" in sql


def test_system_tables_have_no_tenant_policy() -> None:
    for table in rls.SYSTEM_TABLES:
        sql = "\n".join(rls.enable_rls_sql(table))
        assert "system_access" in sql
        assert "tenant_isolation" not in sql


def test_global_tables_hold_no_user_data() -> None:
    for table in rls.GLOBAL_TABLES:
        assert "user_id" not in Base.metadata.tables[table].c


def _all_migration_sql() -> str:
    """What the migrations run in total: 0001's setup plus each later revision's tables."""
    statements = list(rls.setup_sql())
    for tables in rls.LATER_TABLES.values():
        for table in tables:
            statements += rls.table_sql(table)
    return "\n".join(statements)


def test_initial_setup_skips_later_tables() -> None:
    """0001 is frozen: setup_sql() must not grow when a later revision adds a table."""
    sql = "\n".join(rls.setup_sql())
    for tables in rls.LATER_TABLES.values():
        for table in tables:
            assert f" {table} " not in sql
            assert f" {table}\n" not in sql


def test_later_tables_are_classified_once() -> None:
    later = [table for tables in rls.LATER_TABLES.values() for table in tables]
    assert len(later) == len(set(later))
    assert set(later) <= ALL_TABLES


def test_setup_enables_rls_and_grants_for_every_table() -> None:
    sql = _all_migration_sql()
    for table in PROTECTED:
        assert f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY" in sql
        assert f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY" in sql
    for table in ALL_TABLES:
        assert f"ON {table} TO {rls.APP_ROLE}" in sql
    assert f"GRANT SELECT, INSERT ON audit_logs TO {rls.APP_ROLE}" in sql
    assert "NOBYPASSRLS" in sql
    assert "NOLOGIN" in sql


def test_migrations_create_every_table() -> None:
    versions = migrate.MIGRATIONS_DIR / "versions"
    initial = (versions / "0001_initial.py").read_text(encoding="utf-8")
    for table in ALL_TABLES:
        revision = next((rev for rev, tables in rls.LATER_TABLES.items() if table in tables), None)
        if revision is None:
            source = initial
        else:
            [path] = versions.glob(f"{revision}_*.py")
            source = path.read_text(encoding="utf-8")
            assert f'rls.LATER_TABLES["{revision}"]' in source  # grants and RLS applied
        quoted = rf"""\(\s*['"]{re.escape(table)}['"]"""
        assert re.search(r"op\.create_table" + quoted, source), table
        assert re.search(r"op\.drop_table" + quoted, source), table


@pytest.mark.parametrize("bad", [0, -1, True])
async def test_tenant_scope_rejects_invalid_user_ids(bad: int) -> None:
    # Validation happens before any connection is opened, so no factory is needed.
    with pytest.raises(ValueError, match="positive integer"):
        await tenant_scope(cast(SessionFactory, None), bad).__aenter__()


def test_ensure_owned_hides_foreign_rows() -> None:
    row = models.UserSource(user_id=1, source_chat_id=1)
    assert ensure_owned(row, user_id=1, what="source") is row
    with pytest.raises(NotFoundError, match="source not found"):
        ensure_owned(row, user_id=2, what="source")
    with pytest.raises(NotFoundError, match="source not found"):
        ensure_owned(None, user_id=1, what="source")
