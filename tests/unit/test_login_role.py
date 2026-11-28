"""Runtime database login (db/login_role.py): SCRAM verifier and the owner-side SQL."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re

from pydantic import SecretStr

from polytranslate.db import login_role
from polytranslate.db.rls import APP_ROLE

RUNTIME_LOGIN = SecretStr("unit-runtime-" + "x" * 20)
_VERIFIER = re.compile(
    r"SCRAM-SHA-256\$4096:([A-Za-z0-9+/=]+)\$([A-Za-z0-9+/=]+):([A-Za-z0-9+/=]+)"
)


def test_verifier_matches_scram_sha_256() -> None:
    salt = bytes(range(16))
    verifier = login_role.scram_verifier(RUNTIME_LOGIN, salt=salt)
    match = _VERIFIER.fullmatch(verifier)
    assert match is not None
    assert base64.b64decode(match[1]) == salt

    # Independent derivation (RFC 5802): StoredKey = H(HMAC(SaltedPassword, "Client Key")).
    salted = hashlib.pbkdf2_hmac("sha256", RUNTIME_LOGIN.get_secret_value().encode(), salt, 4096)
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    assert base64.b64decode(match[2]) == hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
    assert base64.b64decode(match[3]) == server_key


def test_verifier_uses_a_fresh_salt() -> None:
    assert login_role.scram_verifier(RUNTIME_LOGIN) != login_role.scram_verifier(RUNTIME_LOGIN)


def test_sync_sql_never_holds_the_plain_secret() -> None:
    statements = login_role.sync_statements("polytranslate_runtime", RUNTIME_LOGIN)
    joined = "\n".join(statements)
    assert RUNTIME_LOGIN.get_secret_value() not in joined
    assert "PASSWORD 'SCRAM-SHA-256$4096:" in joined


def test_runtime_login_is_least_privilege() -> None:
    joined = "\n".join(login_role.sync_statements("polytranslate_runtime", RUNTIME_LOGIN))
    for attribute in ("NOSUPERUSER", "NOINHERIT", "NOBYPASSRLS", "NOCREATEDB", "NOCREATEROLE"):
        assert attribute in joined
    assert "NOREPLICATION" in joined
    # Its only privilege is membership of the RLS-bound application role (SET ROLE target).
    assert f"GRANT {APP_ROLE} TO polytranslate_runtime" in joined
    assert "GRANT ALL" not in joined.upper()
    assert "SUPERUSER " not in joined.replace("NOSUPERUSER", "")
