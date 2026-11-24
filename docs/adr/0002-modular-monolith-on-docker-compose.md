# ADR-0002: Modular monolith on Docker Compose

* **Status:** Accepted
* **Date:** 2026-11-24
* **References:** SRS Annex A, NFR-012, Phase 0 report §3.1-3.2, P0-06

## Context

The system has several long-running roles: the aiogram bot, the Telethon listener (sharded),
an outbox relay, translation and delivery workers, and a scheduler. The design load is
modest (100 users / 500 sources, P0-01 / OD-07 still open). It runs on a single VPS. The team is
small, and NFR-012 asks for a structure that can be split later.

## Decision

* One Python package `polytranslate` with domain modules (`core`, `security`, `db`, `domain`,
  `telegram`, `translation`, `media`, `jobs`) and thin entrypoints in `apps/`.
* One container image. Each role runs as its own Compose service that starts the same image
  with a different command.
* `domain/` stays transport-agnostic, so a web admin API can be added later (P0-06) without
  touching business logic.
* Module dependency direction: `apps` → `telegram`/`translation`/`jobs`/`media` → `domain` →
  `db`/`security` → `core`. `core` imports no other project module.

## Consequences

* A single build, a single lock file and a single test suite. Deployments stay simple.
* Roles scale independently (more listener shards, more workers) with no network API
  between them.
* Module boundaries depend on discipline. An import-linter contract can enforce them once
  real modules exist (from Phase 2).

## Alternatives considered

* **Microservices:** operational cost (networking, versioning, tracing) is not justified at this
  load.
* **A single process for everything:** a crash or a FloodWait storm in the listener would take the
  bot down with it, and roles could not be scaled separately.
