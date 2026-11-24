# ADR-0005: Structured logging with secret redaction

* **Status:** Accepted
* **Date:** 2026-11-24
* **References:** NFR-003, NFR-007, risk S-3, Phase 0 report §6

## Context

Login codes, 2FA passwords, phone numbers, session strings and tokens pass through this
system. A single leaked log line can hand over a user's whole Telegram account. Third-party
libraries (Telethon, aiogram, HTTP clients) log through the stdlib and may include request data
at DEBUG level.

## Decision

* `structlog` is configured once with `polytranslate.core.logging.configure_logging()`. stdlib
  logging goes through the same `ProcessorFormatter`, so **library logs pass the same pipeline**.
* Output is JSON in prod (one object per line, UTC ISO timestamps, `service` and `env` fields) and
  a console renderer in dev.
* `redact_processor` is the **last processor before rendering**. It works on two levels:
  1. **Key-based:** values of sensitive keys are replaced with `[REDACTED]` at any depth. Keys
     are normalised (camelCase, separators), then matched against exact names (`code`, `key`,
     `hash`, ...), segments (`password`, `token`, `secret`, `phone`, `dsn`, `cookie`, ...) and
     compounds (`api_hash`, `api_key`, `session_string`, `phone_code_hash`, `two_fa`, ...).
  2. **Pattern-based** scrubbing of all string values, including messages and rendered
     tracebacks: Telegram bot tokens, `sk-...` style API keys, Bearer/Basic credentials,
     credentials inside URLs, `key=value` pairs and E.164 phone numbers.
* `SecretStr` values, bytes and unknown objects are never rendered through their raw `repr`.
* Tracebacks are rendered as plain text without local variables (no "rich" tracebacks with
  locals).
* The `telethon`, `aiogram`, `asyncpg`, `redis`, `taskiq` and `asyncio` loggers are capped at INFO,
  even when the application runs at DEBUG.
* Redaction is a **safety net, not permission**: code must not log message content, codes,
  phone numbers or session data. Code review checks this.

## Consequences

* Unit tests pin the behaviour: nested redaction, stdlib bridging, traceback scrubbing,
  console and JSON renderers, and suppression of Telethon DEBUG output.
* Regex scrubbing costs a little CPU per log line. This is acceptable at the expected log
  volume.
* False positives (for example a field called `code` holding an HTTP status) are redacted. Use
  explicit names such as `status_code`, which are allowed.
* Pattern scrubbing cannot detect free-form secrets (for example a 2FA password logged as
  plain text). Only discipline and the key-based layer protect against that.

## Alternatives considered

* **stdlib `logging.Filter` only:** it does not cover structlog's event dict and is easy to
  bypass with `extra=`. Rejected.
* **Redacting at the log shipper:** too late, because the secret has already been written to
  disk and to Docker's json-file log. Rejected as the primary control.
