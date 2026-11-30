#!/usr/bin/env bash
# PolyTranslate — single-command installer for a FRESH Ubuntu/Debian server.
#
# Usage:
#   bash <(curl -fsSL https://raw.githubusercontent.com/emadsardarzahi/polytranslate/main/install.sh)
#
# This is the short root-level entry point. The canonical installer is maintained
# at scripts/install.sh. Keep this file in sync with that script.
set -euo pipefail

REPO_URL="${POLYTRANSLATE_REPO:-https://github.com/emadsardarzahi/polytranslate.git}"
INSTALL_DIR="${POLYTRANSLATE_DIR:-/opt/polytranslate}"
BRANCH="${POLYTRANSLATE_BRANCH:-main}"

log() { echo "==> $*"; }
die() { echo "error: $*" >&2; exit 1; }

if [[ "$(id -u)" -eq 0 ]]; then SUDO=(); elif command -v sudo >/dev/null 2>&1; then SUDO=(sudo); else die "not running as root and 'sudo' is not available; re-run as root."; fi
command -v apt-get >/dev/null 2>&1 || die "this installer only supports apt-get based systems (Ubuntu/Debian)."

if ! command -v git >/dev/null 2>&1 || ! command -v curl >/dev/null 2>&1; then
  log "installing git/curl/ca-certificates"
  "${SUDO[@]}" apt-get update -y
  "${SUDO[@]}" apt-get install -y git curl ca-certificates
fi

if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
  log "installing Docker Engine (get.docker.com)"
  curl -fsSL https://get.docker.com | "${SUDO[@]}" sh
fi

if ! docker info >/dev/null 2>&1; then
  log "starting dockerd"
  if command -v systemctl >/dev/null 2>&1 && systemctl is-system-running >/dev/null 2>&1; then
    "${SUDO[@]}" systemctl enable --now docker
  else
    "${SUDO[@]}" dockerd >/tmp/dockerd.log 2>&1 &
    for _ in $(seq 1 30); do docker info >/dev/null 2>&1 && break; sleep 1; done
  fi
  docker info >/dev/null 2>&1 || die "dockerd did not come up, see /tmp/dockerd.log"
fi

CLONE_URL="$REPO_URL"
if [[ -n "${GITHUB_TOKEN:-}" && "$REPO_URL" == https://github.com/* ]]; then
  CLONE_URL="https://${GITHUB_TOKEN}@github.com/${REPO_URL#https://github.com/}"
fi

if [[ -d "$INSTALL_DIR/.git" ]]; then
  log "repo already present at $INSTALL_DIR, pulling latest $BRANCH"
  git -C "$INSTALL_DIR" fetch origin "$BRANCH"
  git -C "$INSTALL_DIR" checkout "$BRANCH"
  git -C "$INSTALL_DIR" pull --ff-only origin "$BRANCH"
else
  log "cloning into $INSTALL_DIR"
  "${SUDO[@]}" mkdir -p "$(dirname "$INSTALL_DIR")"
  "${SUDO[@]}" git clone --branch "$BRANCH" "$CLONE_URL" "$INSTALL_DIR"
  "${SUDO[@]}" chown -R "$(id -u):$(id -g)" "$INSTALL_DIR"
  git -C "$INSTALL_DIR" remote set-url origin "$REPO_URL"
fi

cd "$INSTALL_DIR"
if [[ ! -f .env ]]; then
  log "creating .env"
  cp .env.example .env
  tty="/dev/tty"; [[ -r "$tty" ]] || tty="/dev/stdin"
  read -rp "environment [dev/prod] (default dev): " ENVIRONMENT <"$tty" || true
  ENVIRONMENT="${ENVIRONMENT:-dev}"
  sed -i "s/^ENVIRONMENT=.*/ENVIRONMENT=$ENVIRONMENT/" .env
  echo "--- Telegram credentials (my.telegram.org + @BotFather) ---"
  read -rp  "TELEGRAM_API_ID: " API_ID <"$tty"
  read -rsp "TELEGRAM_API_HASH (hidden): " API_HASH <"$tty"; echo
  read -rsp "BOT_TOKEN (hidden): " BOT_TOKEN_VAL <"$tty"; echo
  read -rp  "ADMIN_IDS (comma-separated numeric Telegram IDs): " ADMIN_IDS_VAL <"$tty"
  sed -i "s|^TELEGRAM_API_ID=.*|TELEGRAM_API_ID=${API_ID}|" .env
  sed -i "s|^TELEGRAM_API_HASH=.*|TELEGRAM_API_HASH=${API_HASH}|" .env
  sed -i "s|^BOT_TOKEN=.*|BOT_TOKEN=${BOT_TOKEN_VAL}|" .env
  sed -i "s|^ADMIN_IDS=.*|ADMIN_IDS=${ADMIN_IDS_VAL}|" .env
  unset API_HASH BOT_TOKEN_VAL
else
  log ".env already exists, leaving it as-is"
  ENVIRONMENT="$(sed -n 's/^ENVIRONMENT=//p' .env | head -1)"
  ENVIRONMENT="${ENVIRONMENT:-dev}"
fi

log "handing off to scripts/bootstrap.sh $ENVIRONMENT"
exec bash scripts/bootstrap.sh "$ENVIRONMENT"
