# ADR-0008: Session encryption with AES-256-GCM and a versioned key ring

* **Status:** Accepted
* **Date:** 2026-11-24
* **References:** SRS session-encryption and key-management NFRs (AES-256-GCM, key outside the DB,
  key version recorded for rotation), Phase 0 report §5 (`encryption_keys`) and §6 (S-1, S-2, S-4,
  S-9), ADR-0004

## Context

Each user's Telethon session string gives full access to their Telegram account. The SRS requires
AES-256-GCM (or equivalent AEAD), a key held outside the database, and a recorded key version so
keys can be rotated. Threats: theft of the DB or a backup (S-1), loss or leak of the key (S-2), and
a session moved to another tenant's row (S-4).

## Decision

* **Library:** `cryptography`'s `AESGCM`. No hand-written cryptography.
* **Key ring:** the `session_keys` secret file (`/run/secrets/session_keys`), read through
  `Settings.session_keys` like the other secrets (ADR-0004). Format: one `<version>:<base64url
  32-byte key>` per line. The highest version is the active key; older versions are only for
  decryption. The file is mounted into application services only, never into PostgreSQL or Redis,
  and is never stored in the DB or in DB backups.
* **Envelope:** `b"PTE1" ‖ key_version (uint32) ‖ nonce (12 random bytes) ‖ ciphertext+tag`.
  The key version travels with the ciphertext, so decryption needs no lookup.
* **AAD:** `header ‖ domain ‖ session_id ‖ user_id`. Binding the header stops version relabelling;
  binding `session_id` and `user_id` means a blob copied to another row or user fails to decrypt.
  This implements the Phase 0 rule `AAD = session_id‖user_id‖key_version`.
* **Nonces:** random 96-bit per encryption. Session writes are rare (login and re-login), so the
  random-nonce bound for one GCM key is far away.
* **Rotation:** `polytranslate add-session-key` adds version N+1 atomically and keeps the older
  versions. After a restart, new writes use N+1. `SessionCipher.rotate()` re-encrypts a row; a
  background job in a later phase walks all rows. An old version is removed from the file only
  after no row uses it (the `encryption_keys` table, Phase 2 schema, records versions and their
  state, never key material).
* **Failure handling:** `DecryptionError` / `KeyRingError` messages never contain key material or
  plaintext, and exceptions are raised `from None` so no inner context leaks. Settings validation
  rejects a malformed ring at startup, and `ENVIRONMENT=prod` requires one.

## Consequences

* A stolen DB or DB backup alone does not reveal sessions.
* Losing `session_keys` makes every session unreadable: all users must log in again. The file must
  be backed up separately from DB backups (DEC-08).
* Anyone with the key file and the DB can decrypt sessions. Admins have no code path to decrypted
  sessions (S-9), but host root access remains a trust boundary.
* Key rotation needs a restart; hot reload is not supported in v1.

## Alternatives considered

* **Fernet:** AES-128-CBC + HMAC. Does not meet the AES-256-GCM requirement and has no AAD.
* **External KMS / Vault with envelope encryption:** stronger key custody, but over-scoped for a
  single VPS in v1 (same reasoning as ADR-0004). The envelope format leaves room to add it later.
* **Key version only in a DB column:** a column can drift from the ciphertext; keeping the version
  in the authenticated header makes the blob self-describing. A column may still mirror it for
  queries.
* **AES-GCM-SIV / XChaCha20-Poly1305:** nonce-misuse resistant or larger nonces, but not needed at
  this write rate, and the SRS names AES-256-GCM.
