# PolyTranslate

Multi-tenant service that reads Telegram sources through each user's own MTProto session,
translates every message into each of the user's target languages, and republishes the
translations through a central bot into the user's destination group (PT-SRS-001 v1.0).

**Status:** Phase 1 (project foundation). There is no product functionality yet: only
configuration, secure logging, tooling, containers and the decision records.

## Layout

```
src/polytranslate/
├── core/         config (pydantic-settings), structlog + redaction, errors
├── apps/         entrypoints; Phase 1: CLI (gen-secrets, config-check, doctor)
├── security/     key ring, ownership guards            (Phase 2)
├── db/           models, repositories, migrations      (Phase 2)
├── domain/       transport-agnostic services           (Phases 2-7)
├── telegram/     aiogram bot, Telethon, Bot API sender (Phases 3, 4, 6)
├── translation/  gateway and provider adapters         (Phase 5)
├── media/        media pipeline                        (Phase 8)
└── jobs/         outbox relay and Taskiq tasks         (Phase 4)
docs/adr/         architecture decision records
```

## Requirements

* Python 3.12 and [uv](https://docs.astral.sh/uv/) for local development
* Docker with Compose v2.23+ (for `env_file.required`)

## Local development

```
uv sync
uv run polytranslate gen-secrets
cp .env.example .env
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

`gen-secrets` creates random `secrets/postgres_pw` and `secrets/redis_pw` and never overwrites
existing files.

## Docker Compose

```
docker compose -f compose.yaml -f compose.dev.yaml up --build
```

The `app-check` service validates configuration and connectivity to PostgreSQL and Redis, then
exits with code 0. Run the test suite, including integration tests, inside the network:

```
docker compose -f compose.yaml -f compose.dev.yaml run --rm -e PT_INTEGRATION=1 tools pytest
```

The `tools` container also starts a local LibreTranslate server (`libretranslate` service, dev
only, en/de/fa models) for the live engine tests. Its first start downloads about 600 MB of
models into the `lt_models` volume; later runs reuse them.

Production:

```
PT_IMAGE_TAG=0.1.0 docker compose -f compose.yaml -f compose.prod.yaml build
PT_IMAGE_TAG=0.1.0 docker compose -f compose.yaml -f compose.prod.yaml up -d
```

PostgreSQL and Redis **never publish ports**, in dev or prod (ADR-0007). Use
`docker compose exec postgres psql -U polytranslate` for manual access.

## Security basics

* Never commit `.env`, `secrets/*` or `*.session` files; they are ignored by git and Docker.
* Every log line passes through secret redaction (ADR-0005). Still: never log message
  content, login codes, phone numbers or session data on purpose.
* `ENVIRONMENT=prod` refuses weak secrets, `DEBUG` logging and non-JSON logs.

## Decisions

See [docs/adr](docs/adr/README.md). Product decisions: `docs/PolyTranslate_Phase0_Decisions_FA.md`.
