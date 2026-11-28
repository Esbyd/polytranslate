# Backup image (Phase 9, DEC-08): pg_dump/pg_restore of the SAME major version as the server,
# plus `age` for encryption. No Python, no application code, no Telegram keys.
#   built by compose.yaml (service "backup"); scripts: backup.sh, restore.sh
FROM postgres:16-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends age \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /backups \
    && chown postgres:postgres /backups \
    && chmod 700 /backups

COPY --chmod=0755 backup.sh restore.sh /usr/local/bin/

# The image's unprivileged "postgres" user; it only needs to read the secrets and write /backups.
USER postgres
WORKDIR /backups

ENTRYPOINT ["/usr/local/bin/backup.sh"]
CMD ["loop"]
