"""Bot API boundary for delivery (FR-016..FR-021, FR-037, FR-040).

Workers talk to Telegram only through :class:`BotApi`. Every Telegram failure arrives as a
:class:`DeliveryError` with a short, stable code; it never carries message text, the bot token
or the original exception (whose request object would contain the text).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Final, Protocol

# Error codes, stored in deliveries.last_error_code (max 64 chars) and logged.
TOPIC_MISSING: Final = "topic_missing"  # the topic was deleted in the group
TOPIC_CLOSED: Final = "topic_closed"  # an admin closed the topic
NOT_FORUM: Final = "not_forum"  # topics were switched off in the group
MISSING_RIGHTS: Final = "missing_rights"
BOT_REMOVED: Final = "bot_removed"
CHAT_NOT_FOUND: Final = "chat_not_found"
CHAT_MIGRATED: Final = "chat_migrated"  # a basic group became a supergroup
FLOOD: Final = "flood_wait"
NETWORK: Final = "network"
SERVER: Final = "server_error"
UNAUTHORIZED: Final = "bot_unauthorized"  # wrong or revoked token: an operator problem
TOO_LARGE: Final = "too_large"
BAD_REQUEST: Final = "bad_request"


class DeliveryError(Exception):
    """A Bot API call failed. ``retryable`` errors are worth another attempt later."""

    def __init__(
        self,
        code: str,
        *,
        retryable: bool,
        retry_after_s: float = 0.0,
        migrate_to_chat_id: int | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.retry_after_s = retry_after_s
        self.migrate_to_chat_id = migrate_to_chat_id


class MemberStatus(enum.StrEnum):
    CREATOR = "creator"
    ADMINISTRATOR = "administrator"
    MEMBER = "member"
    RESTRICTED = "restricted"
    LEFT = "left"
    KICKED = "kicked"


@dataclass(frozen=True, slots=True)
class ChatState:
    """What the bot can see and do in a chat, read from getChat + getChatMember."""

    chat_type: str  # "group", "supergroup", "channel", "private"
    title: str | None
    is_forum: bool
    member_status: MemberStatus
    can_send: bool
    can_manage_topics: bool


class BotApi(Protocol):
    async def send_text(
        self, chat_id: int, text: str, *, topic_id: int | None = None, reply_to: int | None = None
    ) -> int:
        """Send plain text (no parse mode); returns the new message id."""

    async def create_topic(self, chat_id: int, name: str) -> int:
        """Create a forum topic; returns its ``message_thread_id``."""

    async def rename_topic(self, chat_id: int, topic_id: int, name: str) -> None: ...

    async def inspect_chat(self, chat_id: int) -> ChatState: ...

    async def aclose(self) -> None: ...
