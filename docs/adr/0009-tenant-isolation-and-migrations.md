# ADR-0009: Tenant isolation (composite FKs + RLS) and packaged Alembic migrations

* **Status:** Accepted
* **Date:** 2026-11-24
* **References:** SRS §9 (data model), §11 (ownership checks, negative tests), Phase 0 report §5
  (tenant isolation, idempotency keys) and §6 (S-4 IDOR / cross-tenant leaks), ADR-0002, ADR-0008

## Context

PolyTranslate is multi-tenant: one database holds the sources, messages, translations and
encrypted sessions of every user. A single missing `WHERE user_id = ...` would leak one user's
private channel content to another (S-4). The schema also needs versioned migrations that run the
same way in dev, CI and prod.

## Decision

### Three layers of tenant isolation

1. **Repositories (first line).** Tenant repositories can only be built from a `Tenant` scope,
   which carries the owner's `user_id`; every query filters on it. A row owned by someone else is
   reported as `NotFoundError`, never as "forbidden", so IDs cannot be probed.
2. **Composite foreign keys (structural).** Every child table carries `user_id NOT NULL` and
   references its parent through `(user_id, parent_id)` → `UNIQUE(user_id, id)`. A message can
   therefore never point at another user's source, a delivery never at another user's destination.
3. **PostgreSQL row-level security (second line).** All user-owned tables have `ENABLE` + `FORCE
   ROW LEVEL SECURITY` with two policies: `tenant_isolation` (`user_id = app_current_user_id()`)
   and `system_access` (`app_is_system()`). Application code never runs as the table owner: every
   transaction starts with `SET LOCAL ROLE polytranslate_app` (`NOLOGIN NOBYPASSRLS`), then sets
   `app.user_id` or `app.system` with transaction-local `set_config(..., true)`. With neither set,
   a query sees no rows (fail closed).

* `tenant_scope(factory, user_id)` and `system_scope(factory)` are the only ways application code
  gets a session. System scope is for trusted background paths (listener, relay, admin, key
  rotation).
* `source_chats` and `encryption_keys` are global, non-sensitive catalogues without RLS.
  Account-dependent data (`access_hash`) lives in the tenant table `user_sources`.
* `audit_logs` is system-only and append-only: the app role has only `SELECT, INSERT`, and a
  trigger rejects `UPDATE`/`DELETE` even for the owner.

### Schema conventions

* Telegram IDs are `BIGINT`, timestamps are `timestamptz`, enums are `VARCHAR` + `CHECK` (no
  native PG enums: simpler to extend in migrations). Constraint names follow a fixed naming
  convention.
* Idempotency keys from the Phase 0 report: `messages (user_source_id, tg_message_id, version)`,
  `translations (message_id, target_lang, settings_version)`, `deliveries (translation_id,
  destination_id, part_no)`, `job_outbox (dedup_key)`.
* `telegram_sessions`: at most one active session per user (partial unique index). The id is
  allocated from its sequence *before* the insert because it is part of the AES-GCM AAD
  (ADR-0008). A `CHECK` keeps the `key_version` column equal to the version in the authenticated
  ciphertext header.
* Usage, pricing and quota tables are added with the translation gateway in Phase 5.

### Migrations

* Alembic scripts ship **inside the package** (`polytranslate/db/migrations`) and run through
  `polytranslate migrate` (upgrade/downgrade/current). The runtime image needs no `alembic.ini`.
* The DB URL comes from `Settings` at run time and is passed straight to the engine; it is never
  written to the Alembic config or logs. Engines use `hide_parameters=True`.
* A transaction-level advisory lock serialises concurrent migration runs.
* Revision files are **frozen**: the initial revision was rendered once from the models and is not
  regenerated. A test compares the migrated schema with the models (autogenerate diff must be
  empty), and a test checks every table is classified in `polytranslate.db.rls`.
* A one-shot `migrate` Compose service runs `upgrade head` before application services start.

## Consequences

* A forgotten filter in a repository returns nothing instead of leaking data; a forgotten
  `user_id` on a child insert fails the composite FK.
* Every new user-owned table needs RLS, policies and grants in its migration. The classification
  test fails until that is done.
* `app.user_id` / `app.system` are settable by any session of the DB role, so RLS protects against
  application bugs, not against SQL injection or a compromised app. Parameterised SQL (SQLAlchemy)
  remains the injection control.
* Cross-tenant background work must explicitly opt into system scope, which makes it visible in
  code review.

## Alternatives considered

* **Application filters only:** one missed filter leaks data; rejected as the only layer.
* **Schema or database per tenant:** strong isolation, but migrations, pooling and backups grow
  with the number of users; over-scoped for ~100 users on one VPS.
* **A separate login role for the app:** cleaner, but needs a second credential and an init script
  in the Postgres container. `SET LOCAL ROLE` to a `NOLOGIN` role gives the same RLS behaviour with
  the existing secret; a dedicated login role can follow in Phase 9 hardening.
* **Autogenerated migrations at deploy time:** non-reviewable and non-reproducible; rejected.
