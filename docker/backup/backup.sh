#!/usr/bin/env bash
# Encrypted PostgreSQL backup (Phase 9, DEC-08 / S-1, S-2).
#
#   backup.sh loop    one backup a day at PT_BACKUP_AT (UTC); the Compose service runs this
#   backup.sh once    one backup now, then retention
#   backup.sh check   healthcheck: exit 1 unless the newest backup is younger than
#                     PT_BACKUP_MAX_AGE_H hours
#
# pg_dump (custom format) is piped straight into `age` with the PUBLIC recipient key, so no
# plaintext dump ever touches the disk. The private key is not on this server: only the
# operator can decrypt (see restore.sh and docs/runbooks). Telegram session keys, media files
# and the secrets/ folder are never part of a dump.
set -euo pipefail
umask 077

BACKUP_DIR="${PT_BACKUP_DIR:-/backups}"
RECIPIENTS="${PT_BACKUP_RECIPIENTS:-/run/secrets/backup_recipients}"
KEEP_DAYS="${PT_BACKUP_KEEP_DAYS:-14}"
AT="${PT_BACKUP_AT:-03:00}"
MAX_AGE_H="${PT_BACKUP_MAX_AGE_H:-26}"
RETRY_S="${PT_BACKUP_RETRY_S:-900}"
PREFIX="polytranslate-"
SUFFIX=".dump.age"
export PGHOST="${PGHOST:-postgres}" PGUSER="${PGUSER:-polytranslate}"
export PGDATABASE="${PGDATABASE:-polytranslate}"

log() {  # one JSON line per event, like the application logs; never carries a secret
    printf '{"ts":"%s","service":"backup","event":"%s"%s}\n' \
        "$(date -u +%FT%TZ)" "$1" "${2:+,$2}"
}

load_password() {
    # Read from the Compose secret; never on a command line, never logged.
    local file="${PT_POSTGRES_PW_FILE:-/run/secrets/postgres_pw}"
    [[ -r "$file" ]] || { log backup_not_configured '"reason":"postgres_pw secret is missing"'; return 1; }
    PGPASSWORD="$(<"$file")"
    export PGPASSWORD
}

check_recipients() {
    if [[ ! -f "$RECIPIENTS" ]] || ! grep -q '^age1' "$RECIPIENTS"; then
        log backup_not_configured \
            '"reason":"secrets/backup_recipients must hold an age public key (age1...)"'
        return 1
    fi
}

newest_backup() {
    find "$BACKUP_DIR" -maxdepth 1 -type f -name "${PREFIX}*${SUFFIX}" -printf '%T@ %p\n' \
        | sort -n | tail -n 1 | cut -d' ' -f2-
}

has_backup_within_min() {
    [[ -n "$(find "$BACKUP_DIR" -maxdepth 1 -type f -name "${PREFIX}*${SUFFIX}" \
        -mmin "-$1" -print -quit)" ]]
}

prune() {
    # Retention: drop backups (and their checksums) older than KEEP_DAYS, plus stale partials.
    # The backup just written is never older than KEEP_DAYS, so at least one always remains.
    local removed
    removed="$(find "$BACKUP_DIR" -maxdepth 1 -type f \
        \( -name "${PREFIX}*${SUFFIX}" -o -name "${PREFIX}*${SUFFIX}.sha256" \) \
        -mmin "+$((KEEP_DAYS * 1440))" -print -delete | wc -l)"
    find "$BACKUP_DIR" -maxdepth 1 -type f -name ".*.partial" -mmin +1440 -delete
    log backup_pruned "\"removed\":${removed},\"keep_days\":${KEEP_DAYS}"
}

# Explicit error checks instead of `set -e`: callers use `run_backup || ...`, which turns
# errexit off inside the function.
run_backup() {
    check_recipients || return 1
    load_password || return 1
    mkdir -p "$BACKUP_DIR" || return 1
    local name tmp final
    name="${PREFIX}$(date -u +%Y%m%dT%H%M%SZ)${SUFFIX}"
    tmp="${BACKUP_DIR}/.${name}.partial"
    final="${BACKUP_DIR}/${name}"
    log backup_started "\"file\":\"${name}\""
    if ! pg_dump --format=custom --compress=6 --no-password \
        | age --encrypt --recipients-file "$RECIPIENTS" --output "$tmp"; then
        rm -f "$tmp"
        log backup_failed '"reason":"pg_dump or age failed (see the lines above)"'
        return 1
    fi
    if [[ "$(head -c 21 "$tmp")" != "age-encryption.org/v1" ]]; then
        rm -f "$tmp"
        log backup_failed '"reason":"output is not an age file"'
        return 1
    fi
    mv "$tmp" "$final" || return 1
    (cd "$BACKUP_DIR" && sha256sum "$name" >"${name}.sha256") || return 1
    log backup_done "\"file\":\"${name}\",\"bytes\":$(stat -c %s "$final")"
    prune
}

seconds_until() {  # seconds from now until the next HH:MM (UTC)
    local now target
    now="$(date -u +%s)"
    target="$(date -u -d "today $1" +%s)"
    ((target > now)) || target="$(date -u -d "tomorrow $1" +%s)"
    echo $((target - now))
}

case "${1:-loop}" in
    once)
        run_backup
        ;;
    check)
        has_backup_within_min $((MAX_AGE_H * 60)) || { echo "no backup in the last ${MAX_AGE_H}h"; exit 1; }
        echo "newest: $(basename "$(newest_backup)")"
        ;;
    loop)
        date -u -d "today $AT" >/dev/null 2>&1 || { log backup_not_configured "\"reason\":\"PT_BACKUP_AT is not HH:MM\""; exit 2; }
        log backup_scheduler_started "\"at_utc\":\"${AT}\",\"keep_days\":${KEEP_DAYS}"
        while true; do
            # First start, or a missed run: back up now instead of waiting for tomorrow.
            if ! has_backup_within_min $((23 * 60)); then
                if ! run_backup; then
                    sleep "$RETRY_S"
                    continue
                fi
            fi
            sleep "$(seconds_until "$AT")"
        done
        ;;
    *)
        echo "usage: backup.sh [loop|once|check]" >&2
        exit 2
        ;;
esac
