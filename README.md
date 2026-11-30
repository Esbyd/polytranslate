# PolyTranslate

[English](README.md) · [فارسی](README.fa.md)

**A multi-tenant Telegram translation relay** — users connect their own Telegram accounts, select source chats, and receive translated messages in a dedicated destination forum group.

> **Project status:** The implementation has reached the Phase 9 engineering milestone. Core services, migrations, security controls, media handling, monitoring, and deployment tooling are present. This is **not yet declared production-ready**: the live end-to-end acceptance test with real Telegram accounts/bot credentials and the remaining operational risk sign-offs are still required. See the Persian production evidence and risk register.

## What it does

- **Multi-tenant architecture:** each user's data and sources are isolated with PostgreSQL row-level security (RLS).
- **Telegram account connection:** QR login is primary; phone/code login and 2FA are supported as fallback. MTProto sessions are encrypted with AES-256-GCM and a versioned key ring.
- **Source ingestion:** a per-user Telethon listener reads selected channels/groups, tracks edits/deletions, and writes jobs to a transactional PostgreSQL outbox.
- **Translation pipeline:** provider abstraction, fallback routing, caching, link/mention preservation, text splitting, retry handling, and per-user quota/cost accounting.
- **Forum delivery:** a central Telegram bot creates/maintains a forum topic for each source and posts translations there, with rate limiting and idempotent delivery.
- **Media:** temporary media storage and reposting for supported photos, videos, and documents; configured maximum upload size is 50 MB.
- **Operations:** Docker Compose services, health heartbeats, admin alerts, migrations, encrypted database backups, restore tooling, and Persian runbooks.

## Translation engines

The current implementation includes:
- **Ollama** — self-hosted LLM inference through Ollama's `/api/chat` endpoint. Configure the server URL and model through environment variables; no cloud API key is required.
- **LibreTranslate** — self-hosted translation service through its HTTP API.
- **Mock provider** — deterministic test/development provider; it is rejected in production.

Ollama is optional and is not bundled into the application image or Compose stack: operators install and manage the Ollama runtime and model separately. The application connects to it over a private network. Never expose an unauthenticated Ollama port (default `11434`) directly to the public internet.

### Ollama configuration

Set the following values in the server's local `.env` file (do not commit that file):

```dotenv
TRANSLATION_PROVIDERS=ollama
OLLAMA_URL=http://<private-ollama-host>:11434
OLLAMA_MODEL=qwen3.5:9b
OLLAMA_MAX_CHARS=6000
OLLAMA_NUM_CTX=8192
```

Use a private address reachable from the PolyTranslate application. The model name must match a model already pulled into the Ollama host. Increase `TRANSLATION_TIMEOUT_S` when CPU-only inference needs more time. You can list multiple providers in fallback order, for example `TRANSLATION_PROVIDERS=ollama,libretranslate`.

## Bot interface languages

The Telegram bot interface is available in Persian and English. It follows each user's Telegram language: Persian is selected for Persian or unknown language settings; other language settings use English.

## Architecture

The application is a Python modular monolith deployed as separate Docker Compose processes:

| Service | Responsibility |
|---|---|
| `bot` | Telegram conversation interface, account linking, admin alerts |
| `listener` | Per-user MTProto source listener |
| `relay` | Moves committed PostgreSQL outbox jobs to Redis |
| `translator` | Translation, cache, quota and provider fallback |
| `deliverer` | Sends translations/media to destination forum topics |
| `janitor` | Removes expired media and retained pipeline data |
| `postgres` | Persistent state, tenant isolation and transactional outbox |
| `redis` | Task queue broker |
| `backup` | Scheduled encrypted PostgreSQL backups (optional profile) |

PostgreSQL and Redis do not publish host ports. Long-running services use a restricted runtime database role; migrations and backups use separate credentials.

## Requirements

- Python 3.12
- [uv](https://docs.astral.sh/uv/) for local development
- Docker Engine and Docker Compose v2 for the full stack
- A Telegram application from [my.telegram.org](https://my.telegram.org)
- A bot token from [@BotFather](https://t.me/BotFather)
- A Telegram user ID for each administrator

For a production VPS, choose resources based on expected users, message volume, media traffic, and retention. The repository does not yet publish a load-tested minimum VPS specification.

## Quick start — Ubuntu/Debian server

The short installer link below supports a fresh Ubuntu/Debian server and interactively requests Telegram credentials. Review the script before running it:

**Short install link:** [install.sh](https://raw.githubusercontent.com/Esbyd/polytranslate/main/install.sh)

```bash
curl -fsSL https://raw.githubusercontent.com/Esbyd/polytranslate/main/install.sh -o install.sh
less install.sh
sudo bash install.sh
```

For a one-line launch (only after reviewing the installer source):

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/Esbyd/polytranslate/main/install.sh)
```

The installer installs Docker if needed, clones the public repository, creates a local `.env`, asks for Telegram credentials without echoing hidden values, generates local secret files, runs migrations, checks connectivity, and starts the services.

For Ollama-backed translation, install Ollama separately on a host with suitable CPU/GPU resources, pull your chosen model, and set these values in the server's local `.env` (do not commit that file):

```dotenv
TRANSLATION_PROVIDERS=ollama
OLLAMA_URL=http://ollama-host:11434
OLLAMA_MODEL=qwen3.5:9b
OLLAMA_MAX_CHARS=6000
OLLAMA_NUM_CTX=8192
TRANSLATION_TIMEOUT_S=120
```

Use the actual private address reachable from the `translator` container. For a model on the same Docker network, use its service name; for a model on another VPS, use a private VPN/tunnel address and firewall the Ollama port. The example model is only an example; choose a model that is already available on your Ollama host. Set `TRANSLATION_PROVIDERS=ollama,libretranslate` to use LibreTranslate as a fallback.

For manual setup, follow:
- [Operations runbook (Persian)](docs/runbooks/operations_FA.md)
- [Backup and restore runbook (Persian)](docs/runbooks/backup-restore_FA.md)
- [Secrets guide](secrets/README.md)

**Important:** Keep `.env`, `secrets/*` (except the explanatory README), Telegram session files, database dumps, and private backup keys off Git. Never paste credentials into issues or discussions. Use a separate test Telegram account and test group before connecting real sources.

## Prebuilt Docker images

Release tags are published to GitHub Container Registry (GHCR) by GitHub Actions:

- Application: `ghcr.io/esbyd/polytranslate:<version>`
- Backup utility: `ghcr.io/esbyd/polytranslate-backup:<version>`

The `main` tag tracks the latest successful build from the default branch. Version tags are published when a `v*` tag is pushed.

```bash
docker pull ghcr.io/esbyd/polytranslate:main
docker pull ghcr.io/esbyd/polytranslate-backup:main
```

For a versioned release (after its image workflow has completed):

```bash
docker pull ghcr.io/esbyd/polytranslate:v0.1.0.0
docker pull ghcr.io/esbyd/polytranslate-backup:v0.1.0.0
```

Deploy with the production Compose override by setting the version in your environment (or `.env`):

```bash
echo 'PT_IMAGE_TAG=v0.1.0.0' >> .env
docker compose -f compose.yaml -f compose.prod.yaml pull
docker compose -f compose.yaml -f compose.prod.yaml up -d
```

The image workflow runs for pushed `v*` tags and can also be started manually from the Actions tab. The first publication must finish before the example pull commands work. Review the release notes and production runbooks before deploying; published images do not imply production readiness.

## Local development

```bash
uv sync --locked --all-groups
uv run polytranslate gen-secrets
cp .env.example .env
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

Run the development stack:

```bash
docker compose -f compose.yaml -f compose.dev.yaml up --build
```

The development Compose file includes a local LibreTranslate service for integration/live-engine tests. The first start downloads language models; subsequent starts reuse the Docker volume.

## Security and privacy

- `.env`, generated secret files, and Telegram session files are excluded by `.gitignore` and `.dockerignore`.
- Telegram sessions are encrypted at rest; key material is stored separately from the database.
- Tenant-owned records are protected with PostgreSQL RLS and ownership checks.
- PostgreSQL and Redis are restricted to the internal Docker network.
- Logs use structured redaction; message bodies and login secrets should not be logged.
- Private content is restricted from third-party providers unless explicit permission is granted by the product policy.
- Backups are encrypted with `age`; the private decryption key must remain off the server.

Read [the risk register](docs/security/risk-register_FA.md) and [production evidence](docs/security/production-evidence_FA.md) before deploying. The current risk register and evidence are drafts pending product-owner acceptance. In particular, complete the real Telegram smoke/acceptance tests, privacy/terms documentation, global spending safeguards, and backup-restore verification on the target production server.

## Project documents

- [Software Requirements Specification — Persian (DOCX)](docs/PolyTranslate_SRS_v1.0_FA_APPROVED.docx)
- [Phase 0 decisions — Persian](docs/PolyTranslate_Phase0_Decisions_FA.md)
- [Architecture Decision Records](docs/adr/README.md)
- [Production evidence — Persian](docs/security/production-evidence_FA.md)
- [Security risk register — Persian](docs/security/risk-register_FA.md)

## AI-assisted collaboration

This repository includes shared instructions for AI coding agents: [AGENTS.md](AGENTS.md) is the canonical guide used by Codex and other agents, and [CLAUDE.md](CLAUDE.md) points Claude Code to the same rules. Both tools are welcome for implementation, review, and testing. Coordinate concurrent edits, inspect the working tree before changes, and never commit secrets or claim tests passed unless they were actually run.

## Contributing

Issues and pull requests are welcome. Please do not include credentials, private Telegram content, real user session files, or production logs in bug reports. Contributions are accepted under the repository's MIT license.

## License

This project is licensed under the [MIT License](LICENSE).
