# ADR-0006: Python toolchain - uv, ruff, mypy, pytest

* **Status:** Accepted
* **Date:** 2026-11-24
* **References:** NFR-017, NFR-019, risk S-13, SRS Annex A (Python 3.12)

## Context

The project needs reproducible builds (a lock file), fast linting and formatting, strict static
typing for a security-sensitive codebase, and a test runner with async support.

## Decision

* **Python 3.12** (`requires-python = ">=3.12,<3.13"`, `.python-version`).
* **uv** for environments and dependency management. `pyproject.toml` with PEP 735
  `[dependency-groups]`. **`uv.lock` is committed**, and Docker builds use `uv sync --locked`, so
  an image can never resolve different versions from the lock. Production images do not contain
  dev dependencies.
* **ruff** for linting and formatting (line length 100). The rule set includes `S` (bandit),
  `ASYNC`, `B`, `PL`, `TRY`, `DTZ` (timezone-aware datetimes, which matter for quotas) and `T20`
  (no stray `print`).
* **mypy --strict** with the pydantic plugin, over `src` and `tests`.
* **pytest** with `pytest-asyncio` (auto mode) and `pytest-cov`. Integration tests carry the
  `integration` marker and run only inside the Compose network (`PT_INTEGRATION=1`).
  `testcontainers` is added in Phase 2, when the first database tests exist.
* **pip-audit** is in the dev group for dependency vulnerability scanning (S-13). It runs in CI and
  before releases.
* Dependencies use lower bounds, plus an upper bound where a major version would break us. Exact
  versions live in `uv.lock`.

## Consequences

* A single command set for local use and CI: `uv run ruff check .`, `uv run ruff format --check .`,
  `uv run mypy`, `uv run pytest`.
* Contributors need uv installed. The Docker `tools` service is an alternative.
* Strict mypy needs explicit types at library boundaries (asyncpg ships no stubs and is
  ignored for missing imports).

## Alternatives considered

* **Poetry / pip-tools:** both work. uv is faster, supports dependency groups natively and
  provides a single binary for Docker builds.
* **black + isort + flake8:** replaced by ruff alone.
* **pyright:** a good option, but mypy with the pydantic plugin fits better with pydantic-settings
  models.
