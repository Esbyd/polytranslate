"""Dedicated runtime login for the long-running services (Phase 9, security audit).

The owner login (``POSTGRES_USER``, a superuser in the official image) is needed only by
``migrate``, backups and operators. The services connect as ``POSTGRES_APP_USER`` instead:

* ``LOGIN NOSUPERUSER NOINHERIT NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION``;
* member of :data:`~polytranslate.db.rls.APP_ROLE` *without* inheritance, so by itself it can do
  nothing but connect and ``SET ROLE`` to the RLS-bound application role (which every
  transaction scope does first, see db/engine.py);
* owns no objects, so a leaked runtime secret cannot change the schema, read other databases
  or switch RLS off.

The Alembic environment calls :func:`sync_statements` as the owner after every upgrade, so the
role exists and its password matches the ``postgres_app_pw`` secret file. The password is sent
as a SCRAM-SHA-256 verifier built here: the plain text never reaches the server, its logs or
``pg_stat_activity``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from typing import Final

from pydantic import SecretStr

from polytranslate.db.rls import APP_ROLE

SCRAM_ITERATIONS: Final = 4096
_SALT_BYTES: Final = 16
# Upper bound on concurrent connections of the runtime login (all services together).
CONNECTION_LIMIT: Final = 100
_ATTRIBUTES: Final = (
    "LOGIN NOSUPERUSER NOINHERIT NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION "
    f"CONNECTION LIMIT {CONNECTION_LIMIT}"
)


def scram_verifier(login: SecretStr, *, salt: bytes | None = None) -> str:
    """PostgreSQL ``SCRAM-SHA-256`` verifier (RFC 5802/7677) for the login secret.

    Config allows printable ASCII only, for which SASLprep is the identity.
    """
    raw = login.get_secret_value().encode("utf-8")
    salt = os.urandom(_SALT_BYTES) if salt is None else salt
    salted = hashlib.pbkdf2_hmac("sha256", raw, salt, SCRAM_ITERATIONS)
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()

    def b64(data: bytes) -> str:
        return base64.b64encode(data).decode("ascii")

    return f"SCRAM-SHA-256${SCRAM_ITERATIONS}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


def app_role_exists_sql() -> str:
    # S608: constant identifier only.
    return f"SELECT 1 FROM pg_roles WHERE rolname = '{APP_ROLE}'"  # noqa: S608


def sync_statements(role: str, login: SecretStr) -> list[str]:
    """Owner-side statements that create/update the runtime login. Idempotent.

    ``role`` is validated by config (lower-case identifier); the verifier is base64 plus
    ``$``/``:``, so neither can break out of the SQL literal.
    """
    verifier = scram_verifier(login)
    # S608: identifiers come from validated config / module constants, never from user input.
    return [
        f"""
DO $do$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN
        CREATE ROLE {role} {_ATTRIBUTES};
    END IF;
END
$do$
""",  # noqa: S608
        f"ALTER ROLE {role} WITH {_ATTRIBUTES} PASSWORD '{verifier}'",
        f"GRANT {APP_ROLE} TO {role}",
        f"""
DO $do$
BEGIN
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO {role}', current_database());
END
$do$
""",
    ]
