# ADR-0007: Network isolation of PostgreSQL and Redis

* **Status:** Accepted
* **Date:** 2026-11-24
* **References:** risk S-10, NFR-003, Phase 0 report §3.1 and §4

## Context

Databases and Redis instances exposed on public interfaces are among the most common causes of
breaches. Docker's published ports bypass host firewalls such as `ufw` by default, because
Docker writes its own iptables rules. The database will hold encrypted Telegram sessions, and
Redis will hold job payloads.

## Decision

* PostgreSQL and Redis **publish no ports** in any Compose file (base, dev or prod). Manual
  access goes through `docker compose exec`.
* They are attached **only** to the `data` network, declared `internal: true` (no route to the
  outside). Application services join both `data` and `egress`, because they need Telegram and
  translation APIs.
* **Redis AUTH is mandatory** (`requirepass` from a secret file), `protected-mode yes`,
  `maxmemory-policy noeviction` (jobs must never be silently evicted), and dangerous commands
  (`FLUSHALL`, `FLUSHDB`, `CONFIG`, `DEBUG`, `SHUTDOWN`) are disabled. Redis runs as an
  unprivileged user.
* PostgreSQL uses `scram-sha-256` authentication.
* Prod hardening: `no-new-privileges`, `cap_drop: ALL` (PostgreSQL keeps only the capabilities
  its entrypoint needs), read-only root filesystem where possible, memory limits and log rotation.
* The application image runs as a non-root user (uid 10001).
* A unit test (`tests/unit/test_deploy_files.py`) fails the build if any service publishes
  `ports`, uses host networking, inlines credentials or runs as root. In Phase 9 an external port
  scan of the VPS is added to the release checklist.

## Consequences

* Developers cannot connect a desktop SQL client directly to the database. They use
  `docker compose exec`, the `tools` service, or an SSH tunnel to a container on the `data`
  network, opened on purpose and for a limited time.
* Moving Redis or PostgreSQL to managed services later needs a new ADR (TLS and IP allow-lists).
