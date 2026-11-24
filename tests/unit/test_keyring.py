from __future__ import annotations

import base64

import pytest
from pydantic import SecretStr

from polytranslate.core.errors import KeyRingError
from polytranslate.security.keyring import KEY_BYTES, KeyRing, generate_key


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii")


def test_parse_picks_highest_version_as_active() -> None:
    k1, k3 = generate_key(), generate_key()
    ring = KeyRing.parse(f"1:{_b64(k1)}\n3:{_b64(k3)}\n")
    assert ring.versions == (1, 3)
    assert ring.active_version == 3
    assert ring.key(1) == k1
    assert ring.key(3) == k3


def test_parse_accepts_semicolons_and_missing_padding() -> None:
    k1, k2 = generate_key(), generate_key()
    text = f"1:{_b64(k1).rstrip('=')}; 2:{_b64(k2)}"
    assert KeyRing.parse(text).versions == (1, 2)


def test_serialize_round_trips() -> None:
    ring = KeyRing({1: generate_key()}).with_new_key()
    again = KeyRing.parse(ring.serialize().get_secret_value())
    assert again.versions == (1, 2)
    assert again.key(2) == ring.key(2)


def test_with_new_key_keeps_old_versions() -> None:
    ring = KeyRing({1: generate_key()})
    rotated = ring.with_new_key()
    assert rotated.active_version == 2
    assert rotated.key(1) == ring.key(1)
    assert ring.active_version == 1  # original is immutable


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "empty"),
        ("no-colon-here", "expected '<version>:<base64url key>'"),
        ("0:" + _b64(b"x" * KEY_BYTES), "out of range"),
        ("1:" + _b64(b"short"), "must be 32 bytes"),
        ("1:!!!!", "expected"),
    ],
)
def test_parse_rejects_bad_input(text: str, message: str) -> None:
    with pytest.raises(KeyRingError, match=message):
        KeyRing.parse(text)


def test_parse_rejects_duplicate_versions_and_reused_keys() -> None:
    key = _b64(generate_key())
    with pytest.raises(KeyRingError, match="duplicate key version"):
        KeyRing.parse(f"1:{key}\n1:{_b64(generate_key())}")
    with pytest.raises(KeyRingError, match="more than one version"):
        KeyRing.parse(f"1:{key}\n2:{key}")


def test_errors_and_repr_never_contain_key_material() -> None:
    raw = generate_key()
    encoded = _b64(raw)
    ring = KeyRing({1: raw})
    assert encoded not in repr(ring)
    assert encoded not in repr(ring.serialize())
    with pytest.raises(KeyRingError) as info:
        KeyRing.parse(f"1:{encoded}\n1:{encoded}")
    assert encoded not in str(info.value)
    with pytest.raises(KeyRingError) as info:
        KeyRing.parse(f"1:{encoded[:-4]}")
    assert encoded[:-4] not in str(info.value)


def test_unknown_version_and_missing_secret() -> None:
    ring = KeyRing({1: generate_key()})
    with pytest.raises(KeyRingError, match="version 9 is not in the key ring"):
        ring.key(9)
    with pytest.raises(KeyRingError, match="not configured"):
        KeyRing.from_secret(None)
    assert KeyRing.from_secret(SecretStr(ring.serialize().get_secret_value())).versions == (1,)
