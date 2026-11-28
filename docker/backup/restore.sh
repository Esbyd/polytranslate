#!/usr/bin/env bash
# Restore an encrypted backup made by backup.sh (Phase 9, DEC-08 / S-1, S-2).
#
#   restore.sh verify  <file.dump.age> <identity>             restore into a scratch database,
#                                                             compare it with the live one, drop it
#   restore.sh restore <file.dump.age> <identity> <database>  restore into <database>; it must
#                                                             not exist yet (never overwrites)
#
# <identity> is the age PRIVATE key file. It is not stored on the server: the operator brings it
# for the restore (a file on a tmpfs, or "-" to read it from stdin) and removes it afterwards.
# The decrypted dump is streamed into pg_restore and never written to disk.
# Runbook: docs/runbooks/backup-restore_FA.md
set -euo pipefail
umask 077
export LC_ALL=C  # byte-wise sort order, as `join` expects

export PGHOST="${PGHOST:-postgres}" PGUSER="${PGUSER:-polytranslate}"
LIVE_DB="${PGDATABASE:-polytranslate}"
SCRATCH_DB="polytranslate_restore_check"

log() {
    printf '{"ts":"%s","service":"restore","event":"%s"%s}\n' \
        "$(date -u +%FT%TZ)" "$1" "${2:+,$2}"
}

die() { log restore_failed "\"reason\":\"$1\""; exit 1; }

load_password() {
    local file="${PT_POSTGRES_PW_FILE:-/run/secrets/postgres_pw}"
    [[ -r "$file" ]] || die "postgres_pw secret is missing"
    PGPASSWORD="$(<"$file")"
    export PGPASSWORD
}

valid_db_name() { [[ "$1" =~ ^[a-z_][a-z0-9_]{0,62}$ ]]; }

db_exists() {
    [[ "$(psql -d postgres -XAtc "SELECT 1 FROM pg_database WHERE datname = '$1'")" == 1 ]]
}

verify_checksum() {
    local file="$1"
    if [[ -f "${file}.sha256" ]]; then
        (cd "$(dirname "$file")" && sha256sum --check --quiet "$(basename "$file").sha256") \
            || die "checksum mismatch: the backup file is damaged"
        log checksum_ok "\"file\":\"$(basename "$file")\""
    else
        log checksum_missing "\"file\":\"$(basename "$file")\""
    fi
}

restore_into() {  # <file> <identity> <database>
    local file="$1" identity="$2" db="$3"
    psql -d postgres -Xqc "CREATE DATABASE \"${db}\"" || die "cannot create database ${db}"
    log restore_started "\"file\":\"$(basename "$file")\",\"database\":\"${db}\""
    # --single-transaction + --exit-on-error: all or nothing.
    if ! age --decrypt --identity "$identity" "$file" \
        | pg_restore --dbname="$db" --single-transaction --exit-on-error --no-password; then
        psql -d postgres -Xqc "DROP DATABASE IF EXISTS \"${db}\"" || true
        die "decryption or pg_restore failed (see the lines above)"
    fi
    log restore_done "\"database\":\"${db}\""
}

table_counts() {  # <database> -> "table count" lines, sorted byte-wise for `join`
    # FORCE ROW LEVEL SECURITY hides tenant rows when no tenant is set. This script connects as
    # the cluster's admin role (POSTGRES_USER, a superuser), which bypasses RLS; with
    # row_security = off, PostgreSQL raises an error instead of returning a silently filtered
    # count if that ever stops being true.
    local db="$1" tables table
    tables="$(psql -d "$db" -XAtc "SELECT tablename FROM pg_tables WHERE schemaname = 'public'" | sort)"
    for table in $tables; do
        printf '%s %s\n' "$table" \
            "$(psql -d "$db" -XAtc "SET row_security = off; SELECT count(*) FROM public.\"${table}\"" | tail -n 1)"
    done
}

[[ $# -ge 3 ]] || { sed -n '2,12p' "$0"; exit 2; }
mode="$1" file="$2" identity="$3"
[[ -f "$file" ]] || die "backup file not found"
[[ "$identity" == "-" || -r "$identity" ]] || die "identity file not readable"
[[ "$(head -c 21 "$file")" == "age-encryption.org/v1" ]] || die "not an age-encrypted file"
load_password
verify_checksum "$file"

case "$mode" in
    verify)
        db_exists "$SCRATCH_DB" && psql -d postgres -Xqc "DROP DATABASE \"${SCRATCH_DB}\""
        restore_into "$file" "$identity" "$SCRATCH_DB"
        revision="$(psql -d "$SCRATCH_DB" -XAtc 'SELECT version_num FROM alembic_version')"
        live_revision="$(psql -d "$LIVE_DB" -XAtc 'SELECT version_num FROM alembic_version')"
        restored="$(table_counts "$SCRATCH_DB")"
        live="$(table_counts "$LIVE_DB")"
        psql -d postgres -Xqc "DROP DATABASE \"${SCRATCH_DB}\""
        echo "table rows_in_backup rows_live"
        join <(echo "$restored") <(echo "$live") || true
        [[ -n "$restored" ]] || die "restored database has no tables"
        [[ "$(cut -d' ' -f1 <<<"$restored")" == "$(cut -d' ' -f1 <<<"$live")" ]] \
            || die "table list differs from the live database"
        log restore_verified "\"revision\":\"${revision}\",\"live_revision\":\"${live_revision}\",\"tables\":$(wc -l <<<"$restored")"
        ;;
    restore)
        target="${4:-}"
        valid_db_name "$target" || die "give a target database name (lowercase, a-z0-9_)"
        db_exists "$target" && die "database ${target} already exists; restore never overwrites"
        restore_into "$file" "$identity" "$target"
        ;;
    *)
        die "unknown mode (use verify or restore)"
        ;;
esac
