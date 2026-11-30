# PolyTranslate — AI coding agent instructions

These instructions apply to the entire repository and are shared by Codex and Claude Code.

## Project facts
- Python 3.12; use `uv` and the committed `uv.lock`.
- This is a multi-tenant Telegram translation relay. Preserve tenant isolation, PostgreSQL RLS, encrypted MTProto sessions, and transactional outbox semantics.
- Read the relevant SRS, ADRs, runbooks, and security risk register before changing architecture or operational behavior.
- The project is not declared production-ready. Do not describe it as production-ready or claim live Telegram acceptance tests passed unless evidence is added.

## Required workflow
1. Inspect the existing implementation and tests before editing. Prefer focused changes over broad rewrites.
2. Do not invent configuration keys, migrations, Telegram API behavior, or provider capabilities. Verify them in source/docs.
3. Never add secrets, real Telegram sessions, private message content, production logs, or populated environment files.
4. Keep dependencies locked. If dependencies change, update `uv.lock` with the project's supported uv workflow.
5. Add or update tests for behavior changes. Keep unit tests independent of live Telegram credentials.
6. Run before finishing:
   - `uv run ruff check .`
   - `uv run ruff format --check .`
   - `uv run mypy`
   - `uv run pytest -m "not integration"`
7. Report commands actually run and their results. Clearly list checks not run and any remaining risks.

## Security and architecture
- Treat all tenant-owned data as tenant-scoped; do not bypass RLS or ownership checks.
- Never log tokens, session strings, message bodies, or cryptographic key material.
- Keep PostgreSQL and Redis private to the internal Docker network.
- Preserve idempotency, retry safety, and outbox guarantees in asynchronous workflows.
- Make schema changes through Alembic migrations and document architectural decisions in `docs/adr/`.

## Collaboration
- Codex and Claude Code may work on the same repository. Before editing, inspect `git status` and current diffs; do not overwrite another agent's uncommitted work.
- Coordinate file ownership when working concurrently. Avoid simultaneous edits to the same file.
- Use small, reviewable commits or pull requests. Never force-push or rewrite shared history unless the repository owner explicitly requests it.
