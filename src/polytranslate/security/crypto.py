"""AES-256-GCM envelope encryption for Telegram sessions (ADR-0008, SRS NFR session encryption).

Envelope layout (integers big-endian)::

    magic       4 bytes   b"PTE1" - format identifier
    key_version 4 bytes   uint32 - key ring version used to encrypt
    nonce      12 bytes   random per encryption
    ciphertext  n bytes   + 16-byte GCM tag

AAD = magic || key_version || context. The header is authenticated, so a blob cannot be
relabelled with another key version, and ``context`` (see :func:`session_context`) binds the
blob to its row and owner: a session copied to another user's row fails to decrypt (S-1, S-4).
"""

from __future__ import annotations

import os
import struct
from typing import Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from polytranslate.core.errors import DecryptionError, KeyRingError
from polytranslate.security.keyring import KeyRing

MAGIC: Final = b"PTE1"
NONCE_BYTES: Final = 12
TAG_BYTES: Final = 16
_HEADER: Final = struct.Struct(">4sI")
HEADER_BYTES: Final = _HEADER.size + NONCE_BYTES
MAX_PLAINTEXT_BYTES: Final = 1 << 20  # a Telethon session string is well under 1 KiB

_SESSION_DOMAIN: Final = b"polytranslate/telegram-session/v1\x00"
_INT64: Final = struct.Struct(">q")


def session_context(*, session_id: int, user_id: int) -> bytes:
    """AAD for a Telegram session row: binds ``session_id`` and its owner ``user_id``.

    The key version is bound separately through the authenticated header.
    """
    try:
        return _SESSION_DOMAIN + _INT64.pack(session_id) + _INT64.pack(user_id)
    except struct.error:
        raise ValueError("session_id and user_id must fit in a signed 64-bit integer") from None


def key_version_of(blob: bytes) -> int:
    """Key version recorded in an envelope; raises :class:`DecryptionError` if malformed."""
    if len(blob) < HEADER_BYTES + TAG_BYTES:
        raise DecryptionError("ciphertext is too short")
    magic, version = _HEADER.unpack_from(blob)
    if magic != MAGIC:
        raise DecryptionError("unknown ciphertext format")
    return int(version)


class SessionCipher:
    """Encrypts with the active key; decrypts with whichever version the envelope names."""

    __slots__ = ("_ring",)

    def __init__(self, ring: KeyRing) -> None:
        self._ring = ring

    @property
    def active_version(self) -> int:
        return self._ring.active_version

    def encrypt(self, plaintext: bytes, *, context: bytes) -> bytes:
        if len(plaintext) > MAX_PLAINTEXT_BYTES:
            raise ValueError(f"plaintext is larger than {MAX_PLAINTEXT_BYTES} bytes")
        version = self._ring.active_version
        header = _HEADER.pack(MAGIC, version)
        nonce = os.urandom(NONCE_BYTES)
        sealed = AESGCM(self._ring.key(version)).encrypt(nonce, plaintext, header + context)
        return header + nonce + sealed

    def decrypt(self, blob: bytes, *, context: bytes) -> bytes:
        version = key_version_of(blob)
        try:
            key = self._ring.key(version)
        except KeyRingError:
            raise DecryptionError(f"key version {version} is not in the key ring") from None
        header = blob[: _HEADER.size]
        nonce = blob[_HEADER.size : HEADER_BYTES]
        try:
            return AESGCM(key).decrypt(nonce, blob[HEADER_BYTES:], header + context)
        except InvalidTag:
            raise DecryptionError(
                "authentication failed (wrong key, wrong context or tampered data)"
            ) from None

    def needs_rotation(self, blob: bytes) -> bool:
        return key_version_of(blob) != self._ring.active_version

    def rotate(self, blob: bytes, *, context: bytes) -> bytes:
        """Re-encrypt under the active key; returns ``blob`` unchanged if already current."""
        if not self.needs_rotation(blob):
            return blob
        return self.encrypt(self.decrypt(blob, context=context), context=context)
