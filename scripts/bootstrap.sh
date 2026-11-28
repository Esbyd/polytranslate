#!/usr/bin/env bash
# One-shot install/start for PolyTranslate (wraps docs/runbooks/operations_FA.md §2).
#
# Usage:
#   bash scripts/bootstrap.sh [dev|prod]      # default: dev
#
# What it still CANNOT do for you (these are secrets only you can supply):
#   - Fill TELEGRAM_API_ID / TELEGRAM_API_HASH / BOT_TOKEN / ADMIN_IDS into .env
#   - Put your age public key into secrets/backup_recipients (needed for `--profile backup`)
# The script stops with a clear message if either is missing.
set -euo pipefail

ENVIRONMENT="${1:-dev}"
cd "$(dirname "${BASH_SOURCE[0]}")/.."

if [[ "$ENVIRONMENT" == "prod" ]]; then
  DC=(docker compose -f compose.yaml -f compose.prod.yaml)
else
  DC=(docker compose -f compose.yaml -f compose.dev.yaml)
fi
echo "==> environment: $ENVIRONMENT"

# 1. docker daemon (sandboxes without systemd need it started manually)
if ! docker info >/dev/null 2>&1; then
  echo "==> starting dockerd"
  dockerd >/tmp/dockerd.log 2>&1 &
  for _ in $(seq 1 30); do docker info >/dev/null 2>&1 && break; sleep 1; done
  docker info >/dev/null 2>&1 || { echo "dockerd did not come up, see /tmp/dockerd.log"; exit 1; }
fi

# 2. .env
if [[ ! -f .env ]]; then
  echo "==> creating .env from .env.example"
  cp .env.example .env
  sed -i "s/^ENVIRONMENT=.*/ENVIRONMENT=$ENVIRONMENT/" .env
fi
if ! grep -qE '^TELEGRAM_API_ID=.+' .env || ! grep -qE '^BOT_TOKEN=.+' .env; then
  echo "error: fill TELEGRAM_API_ID, TELEGRAM_API_HASH and BOT_TOKEN in .env first, then re-run." >&2
  exit 2
fi

# 3. secrets (never overwrites existing files)
echo "==> generating secrets"
uv run polytranslate gen-secrets
if [[ "${DC[*]}" == *prod* ]] && [[ ! -s secrets/backup_recipients ]]; then
  echo "error: secrets/backup_recipients is empty — put your age public key there first" \
       "(docs/runbooks/backup-restore_FA.md §1), then re-run." >&2
  exit 2
fi
HAS_BACKUP_KEY=0
[[ -s secrets/backup_recipients ]] && HAS_BACKUP_KEY=1

# 4. build + migrate + doctor
echo "==> build"
"${DC[@]}" build
echo "==> migrate"
"${DC[@]}" run --rm migrate
echo "==> app-check"
"${DC[@]}" run --rm app-check

# 5. bring everything up
if [[ "$HAS_BACKUP_KEY" == 1 ]]; then
  echo "==> starting all services (with backup profile)"
  "${DC[@]}" --profile backup up -d
else
  echo "==> starting all services (no backup_recipients yet, skipping backup profile)"
  "${DC[@]}" up -d
fi

echo "==> waiting for services to become healthy"
sleep 10
"${DC[@]}" ps -a

cat <<'EOF'

Done. Next steps:
  - Check that every long-running service above shows "healthy".
  - Link a Telegram account:
      <DC> exec bot polytranslate telegram login --tg-user-id <id> --method qr
  - Take a manual backup once secrets/backup_recipients has your age public key:
      <DC> --profile backup run --rm backup once
EOF
