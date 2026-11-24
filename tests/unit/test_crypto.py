from __future__ import annotations

import pytest

from polytranslate.core.errors import DecryptionError
from polytranslate.security.crypto import (
    HEADER_BYTES,
    MAGIC,
    SessionCipher,
    key_version_of,
    session_context,
)
from polytranslate.security.keyring import KeyRing, generate_key

PLAIN = b"1BVtsOK4Bu-telethon-string-session"
CTX_A = session_context(session_id=1, user_id=100)
CTX_B = session_context(session_id=2, user_id=200)


@pytest.fixture
def ring() -> KeyRing:
    return KeyRing({1: generate_key()})


def test_round_trip_and_format(ring: KeyRing) -> None:
    cipher = SessionCipher(ring)
    blob = cipher.encrypt(PLAIN, context=CTX_A)
    assert blob.startswith(MAGIC)
    assert PLAIN not in blob
    assert key_version_of(blob) == 1
    assert len(blob) == HEADER_BYTES + len(PLAIN) + 16
    assert cipher.decrypt(blob, context=CTX_A) == PLAIN


def test_nonce_is_random(ring: KeyRing) -> None:
    cipher = SessionCipher(ring)
    blobs = {cipher.encrypt(PLAIN, context=CTX_A) for _ in range(50)}
    assert len(blobs) == 50


def test_ciphertext_bound_to_owner_and_row(ring: KeyRing) -> None:
    """A session copied into another user's row must not decrypt (S-1 / S-4, A<->B)."""
    cipher = SessionCipher(ring)
    blob = cipher.encrypt(PLAIN, context=CTX_A)
    with pytest.raises(DecryptionError, match="authentication failed"):
        cipher.decrypt(blob, context=CTX_B)
    same_row_other_user = session_context(session_id=1, user_id=200)
    with pytest.raises(DecryptionError):
        cipher.decrypt(blob, context=same_row_other_user)


@pytest.mark.parametrize("position", [0, 5, HEADER_BYTES - 1, HEADER_BYTES, -1])
def test_any_tampering_is_detected(ring: KeyRing, position: int) -> None:
    cipher = SessionCipher(ring)
    blob = bytearray(cipher.encrypt(PLAIN, context=CTX_A))
    blob[position] ^= 0x01
    with pytest.raises(DecryptionError):
        cipher.decrypt(bytes(blob), context=CTX_A)


def test_truncated_and_foreign_blobs(ring: KeyRing) -> None:
    cipher = SessionCipher(ring)
    with pytest.raises(DecryptionError, match="too short"):
        cipher.decrypt(b"PTE1", context=CTX_A)
    with pytest.raises(DecryptionError, match="unknown ciphertext format"):
        cipher.decrypt(b"X" * 64, context=CTX_A)


def test_wrong_key_fails(ring: KeyRing) -> None:
    blob = SessionCipher(ring).encrypt(PLAIN, context=CTX_A)
    other = SessionCipher(KeyRing({1: generate_key()}))
    with pytest.raises(DecryptionError, match="authentication failed"):
        other.decrypt(blob, context=CTX_A)


def test_rotation_reencrypts_with_active_key(ring: KeyRing) -> None:
    old_blob = SessionCipher(ring).encrypt(PLAIN, context=CTX_A)
    rotated_ring = ring.with_new_key()
    cipher = SessionCipher(rotated_ring)

    # Old ciphertexts stay readable after a new key is added.
    assert cipher.decrypt(old_blob, context=CTX_A) == PLAIN
    assert cipher.needs_rotation(old_blob)

    new_blob = cipher.rotate(old_blob, context=CTX_A)
    assert key_version_of(new_blob) == 2
    assert not cipher.needs_rotation(new_blob)
    assert cipher.rotate(new_blob, context=CTX_A) is new_blob

    # Once the old version is retired, only re-encrypted rows remain readable.
    retired = SessionCipher(KeyRing({2: rotated_ring.key(2)}))
    assert retired.decrypt(new_blob, context=CTX_A) == PLAIN
    with pytest.raises(DecryptionError, match="version 1 is not in the key ring"):
        retired.decrypt(old_blob, context=CTX_A)


def test_key_version_cannot_be_relabelled(ring: KeyRing) -> None:
    """Changing the header's key version breaks authentication even if that key exists."""
    two = ring.with_new_key()
    blob = bytearray(SessionCipher(two).encrypt(PLAIN, context=CTX_A))
    blob[4:8] = (1).to_bytes(4, "big")
    with pytest.raises(DecryptionError):
        SessionCipher(two).decrypt(bytes(blob), context=CTX_A)


def test_errors_never_contain_plaintext(ring: KeyRing) -> None:
    blob = SessionCipher(ring).encrypt(PLAIN, context=CTX_A)
    with pytest.raises(DecryptionError) as info:
        SessionCipher(ring).decrypt(blob, context=CTX_B)
    assert PLAIN.decode() not in str(info.value)
    assert info.value.__cause__ is None


def test_session_context_validation() -> None:
    assert session_context(session_id=1, user_id=2) != session_context(session_id=2, user_id=1)
    with pytest.raises(ValueError, match="64-bit"):
        session_context(session_id=2**63, user_id=1)
