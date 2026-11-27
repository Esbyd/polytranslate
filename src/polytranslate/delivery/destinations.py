"""Destination group checks (FR-015..FR-018, DEC-06).

:func:`check_destination` asks Telegram what the bot can do in a group, without sending
anything: membership, the right to send, whether topics are on, and whether the bot may manage
topics. The result decides the delivery path:

* ``ok`` + forum + topic rights -> one topic per source (P0-02);
* ``ok`` otherwise              -> plain sends (DEC-06), in a forum into its General topic;
* anything else                 -> no delivery until the user fixes it (the reason says how).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass

from polytranslate.db.models import BotStatus
from polytranslate.delivery import bot as api
from polytranslate.delivery.bot import BotApi, DeliveryError, MemberStatus


class CheckReason(enum.StrEnum):
    OK = "ok"
    NOT_A_GROUP = "not_a_group"  # a channel or a private chat
    BOT_NOT_MEMBER = "bot_not_member"  # add the bot to the group
    NO_SEND_RIGHTS = "no_send_rights"  # allow the bot to send messages
    CHAT_NOT_FOUND = "chat_not_found"  # wrong id, or the bot was never added


@dataclass(frozen=True, slots=True)
class CheckResult:
    bot_status: BotStatus
    reason: CheckReason
    title: str | None = None
    is_forum: bool = False
    can_manage_topics: bool = False

    @property
    def uses_topics(self) -> bool:
        return self.bot_status is BotStatus.OK and self.is_forum and self.can_manage_topics


_GONE = frozenset({MemberStatus.LEFT, MemberStatus.KICKED})


async def check_destination(bot: BotApi, chat_id: int) -> CheckResult:
    """Retryable Bot API errors (network, flood) propagate; the caller may try again."""
    try:
        state = await bot.inspect_chat(chat_id)
    except DeliveryError as exc:
        if exc.retryable:
            raise
        if exc.code == api.BOT_REMOVED:
            return CheckResult(BotStatus.REMOVED, CheckReason.BOT_NOT_MEMBER)
        return CheckResult(BotStatus.REMOVED, CheckReason.CHAT_NOT_FOUND)
    common = {"title": state.title, "is_forum": state.is_forum}
    if state.chat_type not in {"group", "supergroup"}:
        return CheckResult(BotStatus.PENDING, CheckReason.NOT_A_GROUP, **common)  # type: ignore[arg-type]
    if state.member_status in _GONE:
        return CheckResult(BotStatus.REMOVED, CheckReason.BOT_NOT_MEMBER, **common)  # type: ignore[arg-type]
    if not state.can_send:
        return CheckResult(BotStatus.MISSING_RIGHTS, CheckReason.NO_SEND_RIGHTS, **common)  # type: ignore[arg-type]
    return CheckResult(
        BotStatus.OK,
        CheckReason.OK,
        title=state.title,
        is_forum=state.is_forum,
        can_manage_topics=state.is_forum and state.can_manage_topics,
    )
