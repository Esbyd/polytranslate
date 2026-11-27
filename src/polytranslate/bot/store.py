"""PostgreSQL side of the bot (Phase 7).

User registration runs in system scope (the bot does not know the internal id yet); everything a
user does afterwards runs in that user's tenant scope, so RLS keeps one user away from another
user's rows even if a handler had a bug.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from polytranslate.bot.ui import Sender
from polytranslate.db.engine import SessionFactory, system_scope
from polytranslate.db.models import User, UserStatus


@dataclass(frozen=True, slots=True)
class Registered:
    user_id: int
    status: UserStatus


class UserRegistry(Protocol):
    async def register(self, sender: Sender) -> Registered:
        """Create the user on first contact; refresh the profile fields afterwards."""


def _clip(value: str | None, limit: int = 64) -> str | None:
    return None if value is None else value[:limit]


class DbUserRegistry:
    def __init__(self, factory: SessionFactory) -> None:
        self._factory = factory

    async def register(self, sender: Sender) -> Registered:
        profile = {
            "username": _clip(sender.username),
            "first_name": _clip(sender.first_name),
            "language_code": _clip(sender.language_code, 16),
        }
        async with system_scope(self._factory) as scope:
            stmt = pg_insert(User).values(tg_user_id=sender.tg_user_id, **profile)
            await scope.session.execute(
                stmt.on_conflict_do_update(index_elements=[User.tg_user_id], set_=profile)
            )
            row = (
                await scope.session.execute(
                    select(User.id, User.status).where(User.tg_user_id == sender.tg_user_id)
                )
            ).one()
        return Registered(user_id=row.id, status=row.status)
