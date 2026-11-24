"""Structured logging (structlog) with mandatory secret redaction.

Every log record - from our code *and* from third-party libraries through the stdlib
bridge - passes :func:`redact_processor` before rendering. Redaction works on two levels:

1. **Keys**: values of sensitive keys (``password``, ``bot_token``, ``api_hash`` ...) are
   replaced entirely.
2. **Values**: free text (messages, tracebacks, nested values) is scrubbed for known
   secret shapes (bot tokens, bearer tokens, credentials in URLs, ``key=value`` pairs,
   phone numbers).

Tracebacks are rendered as plain text without local variables. See
docs/adr/0005-structured-logging-and-redaction.md (NFR-003, NFR-007, S-3).
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Mapping
from typing import IO, Final

import structlog
from pydantic import SecretBytes, SecretStr
from structlog.typing import EventDict, Processor, WrappedLogger

from polytranslate.core.config import LogFormat, Settings

REDACTED: Final = "[REDACTED]"
_MAX_DEPTH: Final = 8

_SENSITIVE_EXACT: Final = frozenset({"code", "key", "pin", "hash", "pass", "pw"})
_SENSITIVE_SEGMENTS: Final = frozenset(
    {
        "password", "passwd", "pwd", "pw", "passphrase", "secret", "secrets", "token",
        "authorization", "cookie", "cookies", "otp", "phone", "dsn", "credential",
        "credentials", "apikey", "signature",
    }
)  # fmt: skip
_SENSITIVE_COMPOUNDS: Final = (
    "api_key", "api_hash", "auth_key", "auth_code", "private_key", "session_string",
    "string_session", "session_data", "encryption_key", "login_code", "phone_code",
    "code_hash", "verification_code", "two_fa", "2fa", "set_cookie",
)  # fmt: skip

_CAMEL_BOUNDARY: Final = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_NON_ALNUM: Final = re.compile(r"[^A-Za-z0-9]+")

_VALUE_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    # Telegram bot token: <bot_id>:<35 chars> (also inside ".../bot<token>/..." URLs)
    (re.compile(r"(?<![0-9])\d{5,16}:[A-Za-z0-9_-]{30,}"), "[REDACTED_BOT_TOKEN]"),
    # Provider API keys of the common "sk-..." shape
    (re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}"), "[REDACTED_API_KEY]"),
    # Authorization headers
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), rf"\1 {REDACTED}"),
    # Credentials embedded in URLs: scheme://user:password@host
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^:/@\s]*):[^@/\s]+@"), rf"\1:{REDACTED}@"),
    # key=value / "key": "value" pairs inside free text
    (
        re.compile(
            r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|api[_-]?hash|auth[_-]?key)"
            r"([\"']?\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;&]+)"
        ),
        rf"\1\2{REDACTED}",
    ),
    # International phone numbers (E.164-like, must start with '+')
    (re.compile(r"\+\d[\d ()-]{7,18}\d"), "[REDACTED_PHONE]"),
)

# Libraries that may dump request payloads (login codes, phone numbers) at DEBUG.
_NOISY_LOGGERS: Final = ("telethon", "aiogram", "asyncio", "asyncpg", "redis", "taskiq")


def is_sensitive_key(key: str) -> bool:
    """Return True if a field named ``key`` must never be logged verbatim."""
    normalized = _NON_ALNUM.sub("_", _CAMEL_BOUNDARY.sub("_", key)).lower().strip("_")
    if normalized in _SENSITIVE_EXACT:
        return True
    if _SENSITIVE_SEGMENTS.intersection(normalized.split("_")):
        return True
    return any(compound in normalized for compound in _SENSITIVE_COMPOUNDS)


def scrub_text(text: str) -> str:
    """Remove known secret shapes from free text."""
    for pattern, replacement in _VALUE_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _redact_value(value: object, depth: int) -> object:  # noqa: PLR0911 - flat type dispatch
    if value is None or isinstance(value, bool | int | float):
        return value
    if depth > _MAX_DEPTH:
        return "[TRUNCATED]"
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, SecretStr | SecretBytes):
        return REDACTED
    if isinstance(value, bytes | bytearray | memoryview):
        return f"<{len(value)} bytes>"
    if isinstance(value, Mapping):
        return {
            str(k): (
                REDACTED
                if is_sensitive_key(str(k)) and v is not None
                else _redact_value(v, depth + 1)
            )
            for k, v in value.items()
        }
    if isinstance(value, list | tuple | set | frozenset):
        return [_redact_value(item, depth + 1) for item in value]
    # Unknown objects (exceptions, models, ...) are stringified, then scrubbed,
    # so their repr cannot bypass redaction at render time.
    return scrub_text(str(value))


def redact_processor(_logger: WrappedLogger, _method: str, event_dict: EventDict) -> EventDict:
    """structlog processor: redact sensitive keys and scrub every value."""
    for key in list(event_dict):
        if key.startswith("_"):  # structlog/stdlib internals (e.g. ``_record``)
            continue
        value = event_dict[key]
        if value is not None and is_sensitive_key(key):
            event_dict[key] = REDACTED
        else:
            event_dict[key] = _redact_value(value, 0)
    return event_dict


def _static_fields(**fields: str) -> Processor:
    def processor(_logger: WrappedLogger, _method: str, event_dict: EventDict) -> EventDict:
        for key, value in fields.items():
            event_dict.setdefault(key, value)
        return event_dict

    return processor


def configure_logging(settings: Settings, *, stream: IO[str] | None = None) -> None:
    """Configure structlog and the stdlib root logger. Safe to call more than once."""
    level = logging.getLevelNamesMapping()[settings.log_level]
    output = stream if stream is not None else sys.stderr

    shared: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.stdlib.ExtraAdder(),
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        _static_fields(service=settings.service_name, env=settings.environment.value),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,  # plain text, no local variables
        structlog.processors.UnicodeDecoder(),
        redact_processor,  # must stay last before rendering
    ]

    renderer: Processor
    if settings.log_format is LogFormat.JSON:
        renderer = structlog.processors.JSONRenderer(ensure_ascii=False)
    else:
        renderer = structlog.dev.ConsoleRenderer(
            colors=output.isatty(), exception_formatter=structlog.dev.plain_traceback
        )

    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            *shared,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    handler = logging.StreamHandler(output)
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=shared,
            processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, renderer],
        )
    )
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)

    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(max(level, logging.INFO))
    logging.captureWarnings(capture=True)


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    logger: structlog.stdlib.BoundLogger = structlog.stdlib.get_logger(name)
    return logger
