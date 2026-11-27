"""Row-level security: role, helper functions, grants and policies (ADR-0009).

RLS is the *second* line of defence; repositories always filter on ``user_id`` themselves.

* Application code never runs as the connecting (owner) role. Every transaction starts with
  ``SET LOCAL ROLE polytranslate_app`` - a NOLOGIN, NOBYPASSRLS role - so policies apply.
* Tenant scope sets ``app.user_id``; system scope (listener, workers, admin) sets
  ``app.system = 'on'``. Both are transaction-local (``set_config(..., true)``).
* These settings guard against application bugs, not against SQL injection: any session could
  set them. SQL is always parameterised (SQLAlchemy), which is the injection control.

The SQL here is used by the initial migration. Later migrations that add tables must call
:func:`enable_rls_sql` / :func:`grant_sql` themselves; a unit test checks every table is covered.
"""

from __future__ import annotations

from typing import Final

APP_ROLE: Final = "polytranslate_app"

# table -> owner column used by the tenant policy
TENANT_TABLES: Final[dict[str, str]] = {
    "users": "id",
    "telegram_sessions": "user_id",
    "user_sources": "user_id",
    "source_cursors": "user_id",
    "destination_groups": "user_id",
    "forum_topics": "user_id",
    "messages": "user_id",
    "message_media": "user_id",
    "translations": "user_id",
    "deliveries": "user_id",
    "user_settings": "user_id",
    "user_target_languages": "user_id",
    "job_outbox": "user_id",
    "deletion_requests": "user_id",
    "listener_leases": "user_id",  # revision 0002
    "translation_usage": "user_id",  # revision 0003
    "user_quotas": "user_id",  # revision 0003
}

# Tables created by later revisions. Revision 0001 is frozen and calls setup_sql(), so setup_sql()
# must keep producing exactly the 0001 statements; each later revision calls table_sql() itself.
LATER_TABLES: Final[dict[str, tuple[str, ...]]] = {
    "0002": ("listener_leases",),
    "0003": ("translation_usage", "user_quotas"),
}
_LATER: Final = frozenset(t for tables in LATER_TABLES.values() for t in tables)
# System-only: no tenant policy at all.
SYSTEM_TABLES: Final = ("audit_logs",)
# Shared, non-sensitive catalogues without RLS.
GLOBAL_TABLES: Final = ("source_chats", "encryption_keys")

# Privileges of the application role, per table (default: full DML).
_FULL_DML: Final = "SELECT, INSERT, UPDATE, DELETE"
_PRIVILEGES: Final[dict[str, str]] = {
    "audit_logs": "SELECT, INSERT",  # append-only
    "encryption_keys": "SELECT, INSERT, UPDATE",
}

FUNCTIONS_SQL: Final = (
    """
    CREATE OR REPLACE FUNCTION app_current_user_id() RETURNS bigint
    LANGUAGE sql STABLE PARALLEL SAFE
    AS $fn$ SELECT NULLIF(current_setting('app.user_id', true), '')::bigint $fn$
    """,
    """
    CREATE OR REPLACE FUNCTION app_is_system() RETURNS boolean
    LANGUAGE sql STABLE PARALLEL SAFE
    AS $fn$ SELECT coalesce(current_setting('app.system', true), '') = 'on' $fn$
    """,
    """
    CREATE OR REPLACE FUNCTION audit_logs_block_change() RETURNS trigger
    LANGUAGE plpgsql
    AS $fn$ BEGIN RAISE EXCEPTION 'audit_logs is append-only'; END $fn$
    """,
)
DROP_FUNCTIONS_SQL: Final = (
    "DROP FUNCTION IF EXISTS audit_logs_block_change()",
    "DROP FUNCTION IF EXISTS app_is_system()",
    "DROP FUNCTION IF EXISTS app_current_user_id()",
)

# S608: built only from module constants, never from user input.
CREATE_ROLE_SQL: Final = f"""
DO $do$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN
        CREATE ROLE {APP_ROLE} NOLOGIN NOSUPERUSER NOINHERIT NOBYPASSRLS NOCREATEDB NOCREATEROLE;
    END IF;
END
$do$
"""  # noqa: S608

# Roles are cluster-wide: other databases (e.g. a test DB) may still depend on it.
DROP_ROLE_SQL: Final = f"""
DO $do$
BEGIN
    DROP ROLE IF EXISTS {APP_ROLE};
EXCEPTION WHEN dependent_objects_still_exist THEN
    RAISE NOTICE 'role {APP_ROLE} is still used by another database; kept';
END
$do$
"""

AUDIT_TRIGGER_SQL: Final = (
    "CREATE TRIGGER audit_logs_append_only BEFORE UPDATE OR DELETE ON audit_logs "
    "FOR EACH ROW EXECUTE FUNCTION audit_logs_block_change()"
)


def enable_rls_sql(table: str) -> list[str]:
    statements = [
        f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY",
        f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY",
        f"CREATE POLICY system_access ON {table} USING (app_is_system()) "
        "WITH CHECK (app_is_system())",
    ]
    owner = TENANT_TABLES.get(table)
    if owner is not None:
        condition = f"{owner} = app_current_user_id()"
        statements.append(
            f"CREATE POLICY tenant_isolation ON {table} USING ({condition}) "
            f"WITH CHECK ({condition})"
        )
    return statements


def grant_sql(table: str) -> list[str]:
    privileges = _PRIVILEGES.get(table, _FULL_DML)
    return [f"GRANT {privileges} ON {table} TO {APP_ROLE}"]


def table_sql(table: str) -> list[str]:
    """Grants and RLS for one table added by a later revision."""
    statements = grant_sql(table)
    if table not in GLOBAL_TABLES:
        statements += enable_rls_sql(table)
    return statements


def setup_sql() -> list[str]:
    """Everything the initial migration (0001) runs after its tables exist."""
    statements = [CREATE_ROLE_SQL, *FUNCTIONS_SQL, f"GRANT USAGE ON SCHEMA public TO {APP_ROLE}"]
    initial = [t for t in (*TENANT_TABLES, *SYSTEM_TABLES, *GLOBAL_TABLES) if t not in _LATER]
    for table in initial:
        statements += grant_sql(table)
    for table in initial:
        if table not in GLOBAL_TABLES:
            statements += enable_rls_sql(table)
    statements.append(f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {APP_ROLE}")
    statements.append(AUDIT_TRIGGER_SQL)
    return statements


def teardown_sql() -> list[str]:
    """Reverse of :func:`setup_sql` (policies vanish with their tables)."""
    return [
        f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {APP_ROLE}",
        f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {APP_ROLE}",
        f"REVOKE USAGE ON SCHEMA public FROM {APP_ROLE}",
        *DROP_FUNCTIONS_SQL,
        DROP_ROLE_SQL,
    ]
