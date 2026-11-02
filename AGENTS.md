# Installation and runtime instructions for AI agents

Read README.md before installing. Target: native Windows x64 and the exact Python version in runtime-lock.json.

- Inspect installed tools first. Install missing prerequisites using official sources; let the user complete interactive login, consent, administrator prompts and required restarts.
- Run install-local.ps1 with the verified Python executable. Never overwrite an existing .venv blindly. Run pip check after installation.
- Run scripts/setup_local.py only for a fresh installation. It creates ignored .env/.env.local with a random matching database password and refuses existing files. Preserve existing config and database volumes.
- Have the user enter credentials in local ignored files. Never request secret values in chat, print them, put them on command lines, or commit them. Report missing configuration by variable name only.
- Follow README Telegram onboarding, Gmail OAuth initial consent, Codex Windows sign-in and Serper instructions. Outlook ingestion is not implemented. All startup workers require Telegram/Gmail configuration.
- Keep QUOTATION_PROVIDER=PEAK_MOCK during installation. Do not create production PEAK documents, send messages/emails, purchase services or publish the repository as installation smoke tests.
- Keep model choices from config. If unavailable, explain the access failure and ask before changing the model.

## Local runtime rules

Run **PostgreSQL in Docker** and **all other services as native Windows processes** from .venv.

- Start with start-demo.bat. It runs docker compose up -d postgres, then start-local.ps1.
- If PostgreSQL already runs, use powershell -NoProfile -ExecutionPolicy Bypass -File .\start-local.ps1.
- Never run unqualified docker compose up or enable Compose profiles to start app/workers.
- app, mock-quotation, job-worker, telegram-worker and gmail-worker must use the project's .venv\Scripts\python.exe on Windows. Do not run them in WSL or containers.
- Stop native services with stop-local.ps1; stop-demo.bat also stops PostgreSQL. Do not reset/delete volumes to fix installation problems.
- Before claiming success: verify docker compose ps, Windows process paths, /health, /health/workers after a heartbeat interval, dashboard, pip check and unit tests. Worker liveness alone is insufficient. Explicitly report any integration awaiting user credentials or consent.
- The dashboard has no web login and must remain bound to localhost. No public callback URL is needed for polling or the documented manual Gmail reconnect flow.

## Tests and public copy

- Unit tests: .\.venv\Scripts\python.exe -m pytest tests/unit -q.
- Integration tests recreate schema and require a dedicated database name ending in _test. Never use the operational database. Load test credentials locally without printing DATABASE_URL.
- Synthetic samples are intentional. Do not restore original customer data, vendor mappings or personal paths into this public copy.
- scripts/public_readme.md and scripts/public_agents.md are public release templates. Keep them synchronized with README.md/AGENTS.md when changing installation instructions; prepare_github.py uses them for future curated copies.
