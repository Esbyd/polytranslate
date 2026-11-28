# syntax=docker/dockerfile:1.7
# Multi-stage image: dependencies are installed from uv.lock only (--locked).
# Targets: runtime (prod, default) and dev (adds dev tools, editable install).

ARG PYTHON_VERSION=3.12
ARG UV_VERSION=0.5.11

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

# ------------------------------------------------------------------ base
FROM python:${PYTHON_VERSION}-slim-bookworm AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONFAULTHANDLER=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app \
 # Mount point of the shared media volume (Phase 8). A new named volume copies this owner and
 # mode, so the unprivileged app user can write to it.
 && install -d -o app -g app -m 0700 /var/lib/polytranslate/media
WORKDIR /app

# ------------------------------------------------------------------ builder (prod deps)
FROM base AS builder
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project
COPY README.md ./
COPY src ./src
# --reinstall-package: uv caches the built project wheel by pyproject.toml, so without it a code
# change with the same version would install a stale wheel from the cache mount.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --reinstall-package polytranslate

# ------------------------------------------------------------------ dev-builder (all deps)
FROM builder AS dev-builder
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked

# ------------------------------------------------------------------ dev
FROM base AS dev
COPY --from=dev-builder /app /app
ENV PATH="/app/.venv/bin:${PATH}"
USER app
ENTRYPOINT ["polytranslate"]
CMD ["doctor", "--wait", "60"]

# ------------------------------------------------------------------ runtime (prod)
FROM base AS runtime
COPY --from=builder /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:${PATH}"
USER app
ENTRYPOINT ["polytranslate"]
CMD ["doctor", "--wait", "60"]
