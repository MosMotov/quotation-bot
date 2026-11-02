# Mobile access

Current mock demo: `WEB_LOGIN_ENABLED=false` in `.env.local` allows access without a password,
as requested by the owner. This preference survives start-mobile.ps1. To require the saved
credentials again, set `WEB_LOGIN_ENABLED=true` and restart the local services.

Run `powershell -NoProfile -ExecutionPolicy Bypass -File .\start-mobile.ps1` from the project folder.
It stops the local stack before exposing a tunnel, configures the password gate, starts a native
Windows cloudflared process, updates APP_BASE_URL in .env.local, and starts the Windows stack.
PostgreSQL remains the only Docker service. Existing price/PEAK settings are preserved.

The browser requests a username and password. Credentials are generated once in
`secrets/mobile-login.json` and reused on subsequent starts. Never put them in a URL or Telegram message.
All application routes, documents and APIs require credentials when WEB_LOGIN_ENABLED is true.
Browser mutations also require a matching Origin header. Use HTTPS for mobile access.

Quick Tunnel addresses change on each fresh start. Use the URL printed by the script;
new Telegram responses use it. Previous Telegram messages retain their original links.
The computer and cloudflared must stay running. If cloudflared exits, rerun start-mobile.ps1;
it synchronizes the new URL and restarts the workers. It is not silently restarted with a stale URL.

`powershell -NoProfile -ExecutionPolicy Bypass -File .\stop-mobile.ps1` closes external access only.
Local services and password protection stay enabled. Stopping the local stack also makes the tunnel
unable to serve application data. Do not remove WEB_LOGIN_PASSWORD while a tunnel is running.

No domain or Cloudflare account is required for this temporary setup. Quick Tunnels are intended
for testing and have no uptime guarantee: https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/
