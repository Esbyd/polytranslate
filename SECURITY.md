# Security Policy

## Supported versions

Security fixes are currently targeted at the latest code on the `main` branch. There are no
published stable releases or maintenance branches yet.

## Reporting a vulnerability

Please **do not** report security vulnerabilities in public GitHub issues, discussions, or pull
requests. Use GitHub's **Report a vulnerability** / private vulnerability reporting feature on
this repository to contact the maintainer privately.

Include the affected commit or version, impact, reproduction steps, and any relevant logs with
credentials and personal data removed. Do not attach Telegram session files, bot tokens, API
hashes, database dumps, private keys, or real user messages.

The maintainer will acknowledge the report and coordinate a fix and disclosure timeline. Please
allow time for a fix before making details public.

## Secret exposure

If a Telegram bot token, Telegram API credential, database password, session key, or private
backup key is exposed, revoke or rotate it immediately. Removing the value from the latest
revision does not remove it from Git history or from existing clones.
