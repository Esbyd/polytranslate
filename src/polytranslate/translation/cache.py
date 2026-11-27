"""Translation cache (P0-07, SRS section 10, ADR-0012).

A key covers everything that changes the output: the normalised text, source and target
language, provider, model and the user's settings variant. Two scopes:

* ``shared``    - public channels only (they have a username, no protected content), and only
  while both the admin switch and the user's own setting allow it;
* ``user:<id>`` - everything else. One user's cache can never answer another user's request.

The cache is not critical: any Redis error counts as a miss and never fails a translation.
Keys hold a SHA-256 digest only, never readable text.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Any, Final, Protocol, cast

from polytranslate.core.logging import get_logger
from polytranslate.domain.messages import normalize_text

log = get_logger("polytranslate.translation.cache")

SHARED_SCOPE: Final = "shared"
_KEY_PREFIX: Final = "pt:tr"


def user_scope(user_id: int) -> str:
    if isinstance(user_id, bool) or user_id <= 0:
        raise ValueError("user_id must be a positive integer")
    return f"user:{user_id}"


def choose_scope(
    *,
    user_id: int,
    is_public: bool,
    is_protected: bool,
    admin_allows_shared: bool,
    user_allows_shared: bool,
) -> str:
    """P0-07: the shared scope only for public, unprotected sources with both switches on."""
    if is_public and not is_protected and admin_allows_shared and user_allows_shared:
        return SHARED_SCOPE
    return user_scope(user_id)


def cache_key(
    *,
    scope: str,
    text: str,
    source_lang: str | None,
    target_lang: str,
    provider: str,
    model: str,
    variant: str,
) -> str:
    digest = hashlib.sha256()
    for part in (
        normalize_text(text),
        source_lang or "auto",
        target_lang,
        provider,
        model,
        variant,
    ):
        digest.update(part.encode("utf-8"))
        digest.update(b"\x00")  # separator: ("ab", "c") and ("a", "bc") must differ
    return f"{_KEY_PREFIX}:{scope}:{digest.hexdigest()}"


@dataclass(frozen=True, slots=True)
class CachedTranslation:
    text: str
    detected_source_lang: str | None = None

    def dumps(self) -> str:
        return json.dumps({"t": self.text, "d": self.detected_source_lang}, ensure_ascii=False)

    @classmethod
    def loads(cls, raw: str | bytes) -> CachedTranslation | None:
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict) or not isinstance(data.get("t"), str):
            return None
        detected = data.get("d")
        return cls(
            text=data["t"], detected_source_lang=detected if isinstance(detected, str) else None
        )


class TranslationCache(Protocol):
    async def get(self, key: str) -> CachedTranslation | None: ...

    async def set(self, key: str, value: CachedTranslation, ttl_s: int) -> None: ...


class MemoryCache:
    """Process-local cache for tests and single-process tools."""

    def __init__(self) -> None:
        self._items: dict[str, tuple[float, CachedTranslation]] = {}

    def __len__(self) -> int:
        return len(self._items)

    def keys(self) -> list[str]:
        return list(self._items)

    async def get(self, key: str) -> CachedTranslation | None:
        item = self._items.get(key)
        if item is None:
            return None
        expires, value = item
        if expires <= time.monotonic():
            del self._items[key]
            return None
        return value

    async def set(self, key: str, value: CachedTranslation, ttl_s: int) -> None:
        if ttl_s > 0:
            self._items[key] = (time.monotonic() + ttl_s, value)


class RedisCache:
    """Values expire after ``ttl_s``; Redis runs with ``noeviction``, so the TTL bounds memory."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def get(self, key: str) -> CachedTranslation | None:
        try:
            raw = await cast(Awaitable[bytes | str | None], self._client.get(key))
        except Exception as exc:  # noqa: BLE001 - the cache is optional: a failure is a miss
            log.warning("cache_unavailable", op="get", error_type=type(exc).__name__)
            return None
        return None if raw is None else CachedTranslation.loads(raw)

    async def set(self, key: str, value: CachedTranslation, ttl_s: int) -> None:
        if ttl_s <= 0:
            return
        try:
            await cast(Awaitable[object], self._client.set(key, value.dumps(), ex=ttl_s))
        except Exception as exc:  # noqa: BLE001 - the cache is optional
            log.warning("cache_unavailable", op="set", error_type=type(exc).__name__)
