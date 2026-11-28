# Installation

When the user asks to install this repository, run `powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1` from the clone and verify completion. Work through recoverable prerequisite issues and run it again. Use the Windows account already signed into Codex and GitHub. A public clone alone does not grant access to the owner's deployment credentials. Do not print, request in chat, or commit plaintext credentials. Do not call production PEAK or send test Telegram messages as part of installation.

The installer starts with an empty business database, provisions the existing Telegram workgroup and allowed members, and activates polling on this installation. Use -PrepareOnly for staging when no handover is intended. Preserve private configuration and existing databases. Do not reset or delete volumes as a recovery step.

# Local runtime rules

For this project, run **PostgreSQL in Docker** and run **all other services on Windows**.

- Start the demo with `start-demo.bat`. It runs `docker compose up -d postgres`, then starts the local stack through `start-local.ps1`.
- `app`, `mock-quotation`, `job-worker`, `telegram-worker`, and `gmail-worker` must run as native Windows processes from the project's `.venv`; do not launch them in Docker.
- Never run unqualified `docker compose up` or enable Compose profiles to start the app or workers.
- If PostgreSQL is already running, `powershell -NoProfile -ExecutionPolicy Bypass -File .\start-local.ps1` starts the Windows services directly.
- Before reporting the demo as running, verify PostgreSQL with `docker compose ps` and verify the app and workers are Windows host processes. `start-local.ps1` deliberately refuses to start if Docker app or worker containers are still running.
