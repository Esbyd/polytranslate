# ADR-0004: Configuration and secrets

* **Status:** Accepted
* **Date:** 2026-11-24
* **References:** NFR-003, NFR-007, risks S-1, S-3, S-10, Phase 0 decisions (secrets only in `.env`)

## Context

The service handles very sensitive credentials: the Telegram API ID/hash, bot tokens,
database and Redis credentials, and later provider API keys and the session encryption key ring.
Configuration has to be typed, validated at startup, and impossible to leak through `repr`,
logs or error messages.

## Decision

* `polytranslate.core.config.Settings` (pydantic-settings) is the single source of
  configuration. It is frozen and loaded once through `get_settings()`.
* **Priority:** init kwargs > environment variables > `.env` file > secret files
  (`/run/secrets/<field>`, overridable with `PT_SECRETS_DIR`).
* **Database and Redis credentials are secret files**: `postgres_pw` and `redis_pw`, mounted as
  Docker Compose secrets. PostgreSQL reads its own secret through `POSTGRES_PASSWORD_FILE`. Redis
  gets `requirepass` appended to its config at startup from the same file. These credentials
  never appear in `.env`, in compose files or in `docker inspect` environment output. The
  `polytranslate gen-secrets` command creates random values and never overwrites existing files.
* Telegram credentials (Phase 3) stay in `.env`, as agreed in Phase 0. They may move to secret
  files later without code changes, because every field can be read either way.
* Every secret is a `SecretStr`. Derived values (DSN, Redis URL) are also returned as `SecretStr`.
  `safe_summary()` is the only representation meant for printing.
* Validation errors are reported without input values (`include_input=False`).
* `ENVIRONMENT=prod` enforces: secrets of at least 16 characters that are not placeholder
  values, no `DEBUG` log level, and JSON logs.
* Tests isolate the environment: no real `.env`, secret directory or inherited variables are
  read.

## Consequences

* Misconfiguration fails at startup with a readable message, not at the first request.
* PostgreSQL applies its secret only when it first creates the data volume. Rotating it requires
  `ALTER ROLE` as well; this goes in the operations runbook in Phase 9.
* The session encryption key ring (Phase 2) will follow the same pattern (secret file, never in
  the DB or in backups). That is decided in its own ADR.

## Alternatives considered

* **Everything in `.env`:** simpler, but credentials then show up in `docker inspect`, in
  `/proc/<pid>/environ` and in accidental `env` dumps. Rejected for credentials, kept for
  non-secret settings.
* **External vault (HashiCorp Vault, cloud KMS):** stronger, but over-scoped for a single VPS in
  v1. Can be revisited together with the key ring.
