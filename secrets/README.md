# secrets/

Local secret files mounted into containers as Docker Compose secrets (`/run/secrets/<name>`).
Everything in this folder except this README is git- and docker-ignored.

| File          | Used by                           |
|---------------|-----------------------------------|
| `postgres_pw` | PostgreSQL (initdb) and the app   |
| `redis_pw`    | Redis `requirepass` and the app   |

Create them (existing files are never overwritten):

```
uv run polytranslate gen-secrets
```

Notes:

* PostgreSQL applies its secret only on the **first** start of an empty volume. Changing the file
  later requires `ALTER ROLE` inside the database as well.
* Back these files up separately from database backups (DEC-08 / S-1, S-2).
* On Linux keep the folder private: `chmod 700 secrets`.
