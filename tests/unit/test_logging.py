from __future__ import annotations

import io
import json
import logging
from typing import Any

import pytest
from pydantic import SecretStr

from polytranslate.core.logging import (
    REDACTED,
    configure_logging,
    get_logger,
    is_sensitive_key,
    redact_processor,
    scrub_text,
)
from tests.conftest import PW_KEY, SettingsFactory

# Test fixtures are assembled at runtime so the source never contains credential-shaped text.
BOT_TOKEN = "1234567890:AAH" + "x" * 32
LEAK = "hunter" + "2"
PG_URL = "postgresql://user:" + LEAK + "@postgres:5432/db"
REDIS_URL = "redis://:" + "r3d1s" + "@redis:6379/0"
AUTH_HEADER = "Authorization: " + "Bear" + "er abcdefghijklmnop"


def _lines(buffer: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in buffer.getvalue().splitlines() if line.strip()]


@pytest.mark.parametrize(
    "key",
    [
        PW_KEY, "POSTGRES_PW", "postgres_pw", "bot_token", "botToken", "api_hash",
        "TELEGRAM_API_HASH", "api_key", "apiKey", "authorization", "phone", "phone_number",
        "code", "login_code", "phone_code_hash", "session_string", "two_fa_" + PW_KEY,
        "secret", "dsn", "cookie",
    ],
)  # fmt: skip
def test_sensitive_keys(key: str) -> None:
    assert is_sensitive_key(key)


@pytest.mark.parametrize(
    "key",
    ["event", "user_id", "input_tokens", "status_code", "error_code", "session_id", "level"],
)
def test_non_sensitive_keys(key: str) -> None:
    assert not is_sensitive_key(key)


@pytest.mark.parametrize(
    ("text", "leak"),
    [
        (f"send failed for {BOT_TOKEN}", BOT_TOKEN),
        ("url https://api.telegram.org/bot" + BOT_TOKEN + "/getMe", BOT_TOKEN),
        (f"connect {PG_URL}", LEAK),
        (REDIS_URL, "r3d1s"),
        (AUTH_HEADER, "abcdefghijklmnop"),
        (f"{PW_KEY}={LEAK} user=bob", LEAK),
        ('{"api_key": "abc123xyz"}', "abc123xyz"),
        ("key sk-proj-ABCDEFGHIJKLMNOPQRST", "ABCDEFGHIJKLMNOPQRST"),
        ("call +98 912 345 6789 now", "912 345 6789"),
    ],
)
def test_scrub_text(text: str, leak: str) -> None:
    assert leak not in scrub_text(text)


def test_scrub_keeps_ordinary_text() -> None:
    text = "translated 3 segments to fa at 2026-11-24T18:19:00+03:30 (ratio 0.5)"
    assert scrub_text(text) == text


def test_processor_redacts_nested_structures() -> None:
    event = redact_processor(
        None,
        "info",
        {
            "event": "login",
            PW_KEY: LEAK,
            "maybe_token": None,
            "input_tokens": 42,
            "nested": {"api_key": "k", "items": [{"phone": "+989123456789"}, "ok"]},
            "secret_obj": SecretStr("s"),
            "raw": b"\x00\x01",
            "_record": object(),
        },
    )
    assert event[PW_KEY] == REDACTED
    assert event["maybe_token"] is None
    assert event["input_tokens"] == 42
    assert event["nested"] == {"api_key": REDACTED, "items": [{"phone": REDACTED}, "ok"]}
    assert event["secret_obj"] == REDACTED
    assert event["raw"] == "<2 bytes>"
    assert not isinstance(event["_record"], str)


def test_json_pipeline_redacts(make_settings: SettingsFactory) -> None:
    buffer = io.StringIO()
    configure_logging(make_settings(log_format="json"), stream=buffer)
    fields: dict[str, Any] = {PW_KEY: LEAK, "bot_token": BOT_TOKEN, "user_id": 7}
    get_logger("test").info("user_login", note="ترجمه شد", **fields)
    [line] = _lines(buffer)
    assert line["event"] == "user_login"
    assert line[PW_KEY] == REDACTED
    assert line["bot_token"] == REDACTED
    assert line["user_id"] == 7
    assert line["note"] == "ترجمه شد"
    assert line["service"] == "polytranslate"
    assert line["env"] == "dev"
    assert line["level"] == "info"
    assert LEAK not in buffer.getvalue()


def test_exceptions_are_scrubbed(make_settings: SettingsFactory) -> None:
    buffer = io.StringIO()
    configure_logging(make_settings(), stream=buffer)
    log = get_logger("test")
    try:
        raise RuntimeError(f"connect failed: {PG_URL}")  # noqa: TRY301
    except RuntimeError:
        log.exception("db_error")
    output = buffer.getvalue()
    assert LEAK not in output
    assert "RuntimeError" in output


def test_stdlib_loggers_are_redacted(make_settings: SettingsFactory) -> None:
    buffer = io.StringIO()
    configure_logging(make_settings(), stream=buffer)
    logging.getLogger("thirdparty").warning("token=%s", "abcdef123456")
    logging.getLogger("thirdparty").warning("hello", extra={"api_hash": "deadbeef"})
    output = buffer.getvalue()
    assert "abcdef123456" not in output
    assert "deadbeef" not in output


def test_telethon_debug_is_suppressed(make_settings: SettingsFactory) -> None:
    buffer = io.StringIO()
    configure_logging(make_settings(log_level="DEBUG"), stream=buffer)
    logging.getLogger("telethon.network").debug("raw request payload")
    get_logger("app").debug("app_debug")
    output = buffer.getvalue()
    assert "raw request payload" not in output
    assert "app_debug" in output


def test_console_renderer(make_settings: SettingsFactory) -> None:
    buffer = io.StringIO()
    configure_logging(make_settings(log_format="console"), stream=buffer)
    get_logger("test").warning("hello", **{PW_KEY: LEAK})
    output = buffer.getvalue()
    assert "hello" in output
    assert LEAK not in output
