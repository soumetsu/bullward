# Moving Bullward to the Proxmox homelab

Status: plan only. Nothing here is built yet unless it is marked done. Assessed 2026-12-17/18 against `main` at `7c5c005`.

## Target setup

- **One Debian VM on Proxmox.** A VM is simpler than an LXC container for Docker, since it avoids nesting and AppArmor quirks.
  - 2–4 vCPU. Walk-forward sweeps and backtests are CPU-bound.
  - 6–8 GB RAM.
  - Size storage for the observed SQLite databases, WAL growth, migration backups and option history. The option recorder defaults to a 3 GiB estimated budget and stops below 5 GiB free. Keep backups of both the primary database and paper bars before upgrades.
- **Tailscale on the VM.** Every personal device reaches it as `https://<machine>.<tailnet>.ts.net`.
  - `tailscale serve` terminates HTTPS with a real certificate and forwards to the app on `127.0.0.1`.
  - No router port forwarding. No Tailscale Funnel (that would make it public).
- **One app process.** The backend serves the built frontend, the API and the WebSockets from one origin. The trading engine runs inside that process.
  - Run exactly one copy. Two copies would run two engines against the same portfolios. Live automation holds a lease in the database, so a second backend on the same database does nothing for live runs until 30 seconds after the first one stops; paper automation has no such guard.
  - Keep one recorder, corporate action sync and Shadow Arena runner on the active instance. Set `BULLWARD_OPTION_HISTORY=0` and `BULLWARD_CORPORATE_ACTIONS=0` during isolated rehearsals and use temporary databases.
- **Packaging.** Choose one of two:
  - Docker Compose: one service, with the data and secrets as mounted volumes. Easiest to rebuild and roll back.
  - A systemd unit running the same commands as `scripts/services.py`.
- **Outbound connections only:**
  - Schwab: market data stream and price history.
  - Webull OpenAPI: paper trading.
  - OpenAI, DeepSeek and Gemini.
  - Massive for news and up to two idle-time corporate action requests per night. State Street for issuer distributions and split verification.

## App changes needed before the move

| # | Change | Why | Size |
| --- | --- | --- | --- |
| 1 | Serve a production frontend build (`vite build` → static files served by the backend) instead of the Vite dev server | The dev server is for development only. The frontend already uses relative `/api` paths and `location.host` for WebSockets, so it works on any hostname. | small |
| 2 | Replace the loopback-only check `require_local_dashboard` (about 20 write routes in `main.py`, `option_routes.py`, `analyzer_routes.py`) with signed-in sessions plus an allowed-origin list (the ts.net name) | Today any browser that is not on the same machine is refused | medium |
| 3 | Require a session on the read routes too (positions, preferences, portfolios, decisions) | Every device on the tailnet can reach the app | medium |
| 4 | Session cookie `secure=True` when served over HTTPS (config flag) | The session cookie is set with `secure=False` today (`backend/main.py`) | small |
| 5 | Password reset path, at minimum an admin CLI to reset a password | There is no reset yet | small |
| 6 | Schwab sign-in: add `https://<machine>.<tailnet>.ts.net/...` as a callback URL in the Schwab developer portal, or keep using the existing paste-the-code fallback | Schwab redirects only to the registered `https://127.0.0.1:8182`, which on a laptop points at the laptop, not the server. The redirect happens in your browser, so a tailnet-only callback works. | small, plus a portal change |
| 7 | Dockerfile + compose file (or systemd unit) and a `.env.example` listing the required names without values | The current Python 3.14 environment lives in `.bullward-local/` and is not reproducible elsewhere | medium |
| 8 | Health and backup scripts: a nightly `sqlite3 .backup` copy plus Proxmox VM backups | The database holds all paper history and the engine state | small |

The workstation workspace response now scopes portfolio summaries and automation counts to the selected account. Credential-protected portfolio, order history and automation reads use the existing account guards. Local passwordless profiles and the account directory still support the workstation's local selection flow. The stricter session policy for remote deployment remains part of the cutover work.

The historical Demo API can serve signed-out visitors through the same origin. It uses a separate, temporary replay session and bundled public data. Keep private reads and writes behind the workstation account guards when tightening route access. Demo requires no changes to auth cookies, allowed origins, service startup or broker callbacks.

Already portable:
- the server draws charts with Pillow (no browser needed);
- secrets come from the environment or `.env`;
- all database migrations run at startup;
- trading runs on the server, not in a browser tab;
- times use market calendars (ET), not the machine's time zone.

## Cutover steps (when the changes above are done)

1. Locally, stop automation runs, then stop services: `python -m scripts.services stop`.
2. Make consistent copies with the app stopped:
   - `backend/data/market-observations.sqlite3` and its `*.paper-bars.sqlite3` companion (use `sqlite3 <db> ".backup <copy>"` or copy while stopped);
   - `backend/data/schwab-token.json` and `spread_calibration.json`;
   - the Webull OpenAPI token folder `.bullward-local/webull-openapi/`;
   - once LIVE accounts exist (Prompt 87): `backend/data/broker-fingerprint.key` (losing it changes every account fingerprint, so linked LIVE accounts no longer match), `backend/data/broker-rejections.json` (the Webull rejected-sign-in hold), `backend/data/market-observations.live-ledger.json` (the last live order and the kill switch: a database that is older than it starts with the kill switch pulled) and `backend/data/webull-live-token.json` if present;
   - `.env`.
3. Copy them to the VM over Tailscale (`scp`), outside Git, and `chmod 600` the secret files.
4. Start the app on the VM, then check:
   - `/api/health` returns OK;
   - Schwab status is valid (the refresh token lasts 7 days; re-authorize if it is close to expiry);
   - LIVE: Schwab sign-in now needs a signed-in, password-protected profile, and the profile that completes it becomes the Schwab token owner (only it can connect Schwab LIVE accounts). Sign in to Schwab once from the owner profile on the server;
   - Webull paper is linked (a first OpenAPI token may need approval on your phone);
   - the AI provider health panel looks right.
5. Run the SmokeTest on the VM, then open the app from a phone and a laptop over the tailnet.
6. Disable local autostart so the workstation copy never runs an engine at the same time as the server.

## Later, only if wanted

- **Domain:** a reverse proxy (Caddy) with DNS-challenge certificates, with the name resolving only inside the tailnet (split DNS). Public exposure would additionally need 2FA, rate limiting and alerting.
- **Monitoring:** Uptime Kuma or similar on the homelab, watching `/api/health` and the engine heartbeat.
