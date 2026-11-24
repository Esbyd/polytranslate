"""Versioned AES-256 key ring for session encryption (ADR-0008).

The ring comes from the ``session_keys`` secret file (``/run/secrets/session_keys``), never from
the database or backups. Format: whitespace- or ``;``-separated ``<version>:<base64url key>``
entries, e.g. one per line::

    1:3q2-7w...=
    2:Zm9vYmFy...=

The highest version is the active (encrypting) key; older versions stay for decryption until
every row has been re-encrypted. Error messages and ``repr`` never contain key material.
"""

from __future__ import annotations

import base64
import binascii
import re
import secrets
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from pydantic import SecretStr

from polytranslate.core.errors import KeyRingError

KEY_BYTES: Final = 32  # AES-256
MAX_KEY_VERSION: Final = 2**32 - 1  # stored as uint32 in the ciphertext header
_ENTRY: Final = re.compile(r"(?P<version>[0-9]{1,10}):(?P<key>[A-Za-z0-9_-]+={0,2})")


def generate_key() -> bytes:
    """A fresh random 256-bit key."""
    return secrets.token_bytes(KEY_BYTES)


def _encode_key(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_key(text: str, entry_no: int) -> bytes:
    padded = text + "=" * (-len(text) % 4)
    try:
        raw = base64.b64decode(padded, altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        raise KeyRingError(f"entry {entry_no}: key is not valid base64url") from None
    if len(raw) != KEY_BYTES:
        raise KeyRingError(f"entry {entry_no}: key must be {KEY_BYTES} bytes, got {len(raw)}")
    return raw


class KeyRing:
    """Immutable set of versioned keys; the highest version is active."""

    __slots__ = ("_active", "_keys")

    def __init__(self, keys: Mapping[int, bytes]) -> None:
        if not keys:
            raise KeyRingError("key ring is empty")
        for version, key in keys.items():
            if not 1 <= version <= MAX_KEY_VERSION:
                raise KeyRingError(f"key version {version} is out of range 1..{MAX_KEY_VERSION}")
            if len(key) != KEY_BYTES:
                raise KeyRingError(f"key version {version} must be {KEY_BYTES} bytes")
        if len(set(keys.values())) != len(keys):
            raise KeyRingError("the same key is used for more than one version")
        self._keys: Mapping[int, bytes] = MappingProxyType(dict(keys))
        self._active: int = max(keys)

    # --- construction -------------------------------------------------------
    @classmethod
    def parse(cls, text: str) -> KeyRing:
        keys: dict[int, bytes] = {}
        for entry_no, token in enumerate(text.replace(";", " ").split(), start=1):
            match = _ENTRY.fullmatch(token)
            if match is None:
                raise KeyRingError(f"entry {entry_no}: expected '<version>:<base64url key>'")
            version = int(match["version"])
            if version in keys:
                raise KeyRingError(f"entry {entry_no}: duplicate key version {version}")
            keys[version] = _decode_key(match["key"], entry_no)
        return cls(keys)

    @classmethod
    def from_secret(cls, value: SecretStr | None) -> KeyRing:
        if value is None:
            raise KeyRingError(
                "SESSION_KEYS is not configured (create secrets/session_keys with gen-secrets)"
            )
        return cls.parse(value.get_secret_value())

    def with_new_key(self, key: bytes | None = None) -> KeyRing:
        """A new ring with one more version, which becomes the active key."""
        keys = dict(self._keys)
        keys[self._active + 1] = generate_key() if key is None else key
        return KeyRing(keys)

    # --- access -------------------------------------------------------------
    @property
    def active_version(self) -> int:
        return self._active

    @property
    def versions(self) -> tuple[int, ...]:
        return tuple(sorted(self._keys))

    def key(self, version: int) -> bytes:
        try:
            return self._keys[version]
        except KeyError:
            raise KeyRingError(f"key version {version} is not in the key ring") from None

    def serialize(self) -> SecretStr:
        """File representation (one entry per line), wrapped so it cannot leak by accident."""
        lines = (f"{version}:{_encode_key(self._keys[version])}" for version in self.versions)
        return SecretStr("\n".join(lines) + "\n")

    def __repr__(self) -> str:
        return f"KeyRing(versions={self.versions}, active={self._active})"
