# Hosting preferences (owner decisions)

These come from the owner's own chat messages. They are decisions, not a description of what exists today.

| Date | Decision |
| --- | --- |
| 2026-12-17 | Deployment path: local workstation now, then the Proxmox homelab server. The database is local today and moves to the homelab. Accounts, frontend and backend should stay transferable. |
| 2026-12-18 | **No cloud at all.** Bullward runs on the Proxmox homelab only. |
| 2026-12-18 | **Tailscale for personal access** most of the time (phone, laptop, desktop reach the homelab over the tailnet). |
| 2026-12-18 | **Domain: not yet.** The owner knows how to buy and use one, but probably will not for now. |
| 2027-01-01 | Plan simple updates to the running site and preserve state when migrating the container. |

## What these decisions imply

- **No public exposure.** With Tailscale-only access, nothing needs to be published on the internet and no router port forwarding is needed. This removes most of the hardening a public service would need (rate limiting at the edge, 2FA, abuse protection), although real sign-in is still required because every device on the tailnet can reach the app.
- **HTTPS without a domain.** Tailscale can issue a trusted certificate for the machine's `*.ts.net` name (`tailscale serve` or `tailscale cert`), so secure cookies and the browser's secure-context features work without buying a domain.
- **Single server.** Because there is no cloud and no autoscaling, the current design fits: one backend process runs the trading engine and owns the SQLite database. Postgres and a separate worker process are not needed.
- **A domain later** would mainly give a nicer name, or allow a public endpoint for non-tailnet devices. If one is bought, keep it private first: DNS-challenge certificates through a reverse proxy, with the name resolving only inside the tailnet.
