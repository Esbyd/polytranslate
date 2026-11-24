"""Ownership guard (S-4, IDOR). A row owned by someone else is reported as *not found*, never as
*forbidden*, so callers cannot probe which IDs exist."""

from __future__ import annotations

from typing import Protocol

from polytranslate.core.errors import NotFoundError


class Owned(Protocol):
    @property
    def user_id(self) -> int | None: ...


def ensure_owned[T: Owned](row: T | None, *, user_id: int, what: str) -> T:
    if row is None or row.user_id != user_id:
        raise NotFoundError(f"{what} not found")
    return row
