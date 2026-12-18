# Proxmox homelab notes

Notes for moving Bullward from this workstation to the owner's Proxmox homelab. There is no cloud deployment.

| File | What it holds |
| --- | --- |
| [preferences.md](preferences.md) | The owner's decisions about hosting, network access and domains, with dates |
| [migration-plan.md](migration-plan.md) | What the app needs before the move, the target setup on Proxmox, the cutover steps and backups |

Rules for agents:

- Record a preference here only when the owner states it in chat. Mirror the decision in `docs/user_preferences.md`.
- Never put hostnames with tailnet names, IP addresses, keys, tokens or account IDs in these files. Use placeholders such as `<tailnet>`.
- Keep the plan current. When an app change listed in `migration-plan.md` ships, mark it done there and update `docs/design-pipeline.md`.
