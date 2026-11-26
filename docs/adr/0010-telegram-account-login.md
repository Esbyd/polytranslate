# ADR-0010: Telegram account login, status and disconnect

* **Status:** Accepted
* **Date:** 2026-11-24
* **References:** FR-004..FR-009, decision P0-04, Phase 0 report §3.5, ADR-0005, ADR-0008, ADR-0009

## Context

Each user links their own Telegram account so the listener (Phase 4) can read their sources.
Login needs a phone number, a one-time code and sometimes a 2FA password, all of which are
secrets. Telegram may block a login when the code is sent unchanged through a Telegram chat, and
whatever the user types stays in their chat history. The resulting session string gives full
access to the account.

## Decision

* **Methods (P0-04):** QR login (`qr_login`) is the primary method. The fallback is phone + code,
  where the user types the code with separators (`1 2 3 4 5`, Persian digits accepted). 2FA is
  supported for both. The bot deletes sensitive messages right away. No Mini App in v1.
* **Library:** Telethon with `StringSession`, behind a small `AuthClient` protocol
  (`telegram/auth.py`). `TelethonAuthClient` (`telegram/telethon_client.py`) only translates calls
  and maps library errors to `LoginFailure` codes. The login rules are tested with fakes.
* **Flow state:** in-memory per user, inside the single bot process. A flow holds one connected
  client, expires after 10 minutes, and ends after 3 wrong codes or passwords. Starting a new
  login replaces and disconnects the old one. Fatal errors (flood wait, ban, unknown error) end
  the flow; a mistyped phone or code keeps it open.
* **Storage:** on success the session string is encrypted (ADR-0008) and saved through
  `DbSessionStore`, which opens a tenant transaction per call so RLS limits it to the user
  (ADR-0009). Saving revokes the previous active session.
* **Status (FR-009):** the stored session is probed with `is_authorized()`. A rejected session
  (`AuthKeyUnregistered`, `SessionRevoked`) is marked `INVALID`, which reads as "needs re-login"
  until the next successful login.
* **Disconnect (FR-008):** log out on Telegram on a best-effort basis, then always delete every
  stored session row of the user, ciphertext included.
* **Secrets:** phone, code, password and session string are never logged, never put into
  exception messages (`LoginError` carries only a code) and library exceptions are re-raised
  `from None`, because their text can contain the failed request.

## Consequences

* A restart of the bot loses logins in progress; users start again. This is acceptable for a
  short, interactive flow.
* In-memory flows mean only one bot replica can handle logins. Scaling the bot later needs a
  shared flow store or sticky routing; that would be a new ADR.
* The adapter is only verified against real Telegram by the manual test with a test account
  (Phase 3 exit criterion). Unit tests cover the flow, not Telethon itself.

## Alternatives considered

* **Code login only:** simpler, but codes sent through a chat are often blocked by Telegram and
  stay in chat history.
* **Telegram Mini App form:** keeps secrets out of chat history, but needs a domain and TLS.
  Deferred to a later phase.
* **Pyrogram:** comparable features, but less actively maintained; Telethon was chosen in Phase 0.
* **Flow state in Redis:** survives restarts, but a live MTProto connection cannot be stored, so
  the client would have to reconnect for every step. Not worth it for v1.
