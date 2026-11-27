"""Delivery of translations to destination groups and forum topics (Phase 6).

* :mod:`.bot`         - the Bot API boundary (protocol, error codes, chat state);
* :mod:`.aiogram_bot` - the aiogram 3 adapter; Telegram errors become :class:`DeliveryError`;
* :mod:`.ratelimit`   - per-chat and global send limits (NFR-010, NFR-020);
* :mod:`.render`      - message text: language label, correction mark, source link, splitting;
* :mod:`.destinations`- checks a destination group: membership, send rights, forum, topic rights;
* :mod:`.worker`      - one outbox job delivers one finished translation to every destination;
* :mod:`.store`       - PostgreSQL side of the worker (tenant scope, RLS).
"""
