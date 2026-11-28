# secrets/

Local secret files mounted into containers as Docker Compose secrets (`/run/secrets/<name>`).
Everything in this folder except this README is git- and docker-ignored.

| File          | Used by                           |
|---------------|-----------------------------------|
| `postgres_pw` | Owner login: PostgreSQL (initdb), `migrate` and the backup only |
| `postgres_app_pw` | Runtime login of the services (no superuser, no RLS bypass; created by `migrate`) |
| `redis_pw`    | Redis `requirepass` and the app   |
| `session_keys`| AES-256-GCM key ring for Telegram sessions (app only, ADR-0008) |
| `backup_recipients` | age **public** key(s) for the encrypted backups (backup service only, DEC-08) |

`backup_recipients` is not created by `gen-secrets`: it holds the operator's public key, made on
a separate machine with `age-keygen` (see `docs/runbooks/backup-restore_FA.md`). The matching
**private** key must never be copied to this server.

Create them (existing files are never overwritten):

```
uv run polytranslate gen-secrets
```

Notes:

* `postgres_app_pw` can be rotated any time: change the file, run `migrate upgrade head`, then
  restart the services (the migrate job sets the new password).
* PostgreSQL applies its secret only on the **first** start of an empty volume. Changing the file
  later requires `ALTER ROLE` inside the database as well.
* Back these files up separately from database backups (DEC-08 / S-1, S-2). Losing
  `session_keys` means every user has to log in to Telegram again.
* Rotate the session key with `uv run polytranslate add-session-key`, then restart the services.
  Never delete an old version by hand while rows still use it (see ADR-0008).
* On Linux keep the folder private: `chmod 700 secrets`.
