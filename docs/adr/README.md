# Architecture Decision Records

Format: [MADR-lite](0000-template.md). An accepted ADR is never edited in substance; it is
superseded by a new ADR that links back to it.

| ADR | Title | Status |
|---|---|---|
| [0001](0001-record-architecture-decisions.md) | Record architecture decisions | Accepted |
| [0002](0002-modular-monolith-on-docker-compose.md) | Modular monolith on Docker Compose | Accepted |
| [0003](0003-taskiq-instead-of-celery.md) | Taskiq instead of Celery (deviation from SRS) | Accepted |
| [0004](0004-configuration-and-secrets.md) | Configuration and secrets | Accepted |
| [0005](0005-structured-logging-and-redaction.md) | Structured logging with secret redaction | Accepted |
| [0006](0006-python-toolchain.md) | Python toolchain: uv, ruff, mypy, pytest | Accepted |
| [0007](0007-network-isolation-of-data-services.md) | Network isolation of PostgreSQL and Redis | Accepted |
| [0008](0008-session-encryption-and-key-ring.md) | Session encryption with AES-256-GCM and a versioned key ring | Accepted |
| [0009](0009-tenant-isolation-and-migrations.md) | Tenant isolation (composite FKs + RLS) and packaged Alembic migrations | Accepted |
| [0010](0010-telegram-account-login.md) | Telegram account login, status and disconnect | Accepted |
