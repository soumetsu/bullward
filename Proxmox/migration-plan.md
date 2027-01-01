# Moving Bullward to Proxmox and shipping updates

[Prompt 104](../prompts/104-proxmox-delivery.md) · Plan only, reviewed against `5df0289`. **Next checkpoint is P0.** The workstation stays authoritative until P3. Each checkpoint ends with a written report, verification results and a decision to proceed, revise or stop.

## Recommended setup

Keep the [private homelab and Tailscale](preferences.md). Use a Debian VM on Proxmox with Docker Compose inside. Start with 4 vCPU and 8 GiB RAM, then measure data collection and research together. Reserve capacity for the engine. Use a separate virtual data disk on local storage, included in VM backups. Size it at P0 for the current databases, two restore copies, WAL growth, option history, research snapshots and headroom. Enforce the recorder's free-space floor and a larger release-specific minimum.

One non-root application container runs a single backend process serving the built Vue site, API and WebSockets on one origin. No development server, reload or worker replicas. Only that engine can own paper runs, quotes, recorder, action sync and Arena. An optional [research worker](../docs/strategy-research-plan.md) gets a resource limit, an isolated journal and sanitized snapshots. It cannot access the engine's database, credentials or network.

Run [Tailscale Serve](https://tailscale.com/docs/reference/tailscale-cli/serve) on the VM for tailnet HTTPS to a loopback-only published port. Limit access by tailnet policy and application sign-in. Keep Funnel, public routing and router forwarding off. Keep the tailnet identity outside the app. No purchased domain required.

## P0 · Inventory and prove isolation

- Record the target's Proxmox version, architecture, storage pool, backup destination, CPU, RAM, clock sync, disk growth and reachable devices privately. Check provider egress, calendar and ET daylight-saving behavior. Confirm whether an existing guest needs to move. Never put a real host, secret or identifier in this repository.
- Record the current release, Python and Node versions, schema of both databases, frozen input hashes, `arena_runner.CODE_SIGNATURE`, `spy_research.fingerprint()`, active comparison progress, unpaused run identities, latest orders, ledger freshness and provider ownership. List every mutable path and who writes it. Do not include credentials in reports.
- Build an explicit **maintenance mode** before moving data. Today `backend/main.py` migrates both databases and starts recovery at startup. A health check alone cannot prove isolation. Gate all collectors, automation, reconciliation, token refresh, provider calls, order handlers, scheduling and recovery **before** startup. Require a separate activation step. Fail closed on missing mounts, secrets, wrong database identity or incomplete restoration. Never silently create an empty replacement.
- Rehearse with synthetic fixtures, no production tokens, denied provider egress and temporary databases. Turn off `BULLWARD_OPTION_HISTORY` and `BULLWARD_CORPORATE_ACTIONS` as additional precautions. Prove zero network attempts to venues or paid services, no mutations of the workstation and rejection of duplicate startup.

**Stop** with a private capacity estimate, path manifest, release inventory and isolation test. No real account transfer yet.

## P1 · Package the app and secure remote access

| Deliverable | Acceptance test |
| --- | --- |
| Multi-stage Dockerfile, allowlisted build context, Compose definition and blank settings example | Build from a clean reviewed commit with locked frontend dependencies and pinned runtime inputs. Record the image digest, platform, schema range and dependency manifest. No local data, tokens, notes, fixtures with private content or build secrets in any layer. |
| Built frontend, API and WebSockets on one origin | Serve versioned assets, avoid caching the HTML shell, and keep API errors out of the SPA fallback. Verify reload, stale tab recovery, streams and mobile navigation. |
| Remote access policy | Keep workstation loopback behavior. In server mode replace loopback-only checks with exact host and HTTPS origin validation, trusted proxy restrictions, CSRF protection and authenticated sessions. Deny missing or forged browser origins on sensitive requests. Validate WebSockets too. Test unauthorized profile, portfolio, run, export, stream and account reads and writes. |
| Session and recovery | Require password-protected ownership remotely. Use Secure, HttpOnly, appropriate SameSite cookies, login throttling, revocation and local admin password reset. Protect passwordless profiles during conversion. Limit signed-out access to a narrow allowlist such as login, minimal health and the isolated Demo. |
| Broker sign-in | Keep the registered Schwab flow and manual paste fallback. A remote callback needs explicit portal registration and owner/session/state validation. Test token rotation, refresh persistence and Webull paper approval. No production execution enablement. |

**Stop** after cross-model review, the full repository gate and isolated smoke tests from a phone and laptop including wrong-user and expired-session checks.

## P2 · Make state portable and prove recovery

Define a single configurable state root on the VM data disk with these subdirectories. Prefer mounting whole writable directories so atomic token replacement survives restarts. Keep the mount layout compatible with existing paths until path changes are tested. Some settings read the project-root `.env` directly. Supply a restricted read-only file there.

| Directory | Contents to restore together |
| --- | --- |
| `data/` | Entire mutable `backend/data/` tree. Include primary SQLite, its `.paper-bars.sqlite3` companion, performance reports, Schwab token, spread calibration, broker fingerprint key, broker rejection hold, latest live execution ledger and Webull live token when present. Preserve user data, credential ownership, risk locks and order history. |
| `webull/` | The complete `.bullward-local/webull-openapi/` token directory with restricted ownership. |
| `secrets/` | Environment file, recovery keys and any future signing keys. Use encrypted backups with a recovery key kept separately. Secret files are owner-readable only. |
| `research/` | Campaign journal, checkpoint reports, frozen datasets, licensed imports where permitted, manifests and artifact checksums. Keep paused work paused. |
| `releases/` | Previous and current image digests, portable image exports or verified rebuild inputs, Compose configuration, deployment receipts and rollback instructions. Keep a copy off the VM. |

[Docker bind mounts](https://docs.docker.com/engine/storage/bind-mounts/) point at the VM filesystem. Recreating the app on that VM reuses the mounted directories. Moving the image alone leaves those files behind. Keep SQLite on a local filesystem because [WAL requires same-host access](https://sqlite.org/wal.html). A future Proxmox LXC needs a separate inventory of host bind mounts, which [Proxmox excludes from container backups](https://forum.proxmox.com/threads/how-to-backup-mount-point.128582/).

- **Nightly** use the [SQLite backup API](https://sqlite.org/backup.html) for each database. A single database snapshot cannot establish consistency across several databases and side files. Coordinate a write barrier outside trading hours for a matched restore set, or label the copies independent and unsuitable for cutover. Include mutable files, signatures, checksums and schema versions. Protect the VM backup separately on another homelab device. Proposed retention is seven daily and four weekly sets. Monitor backup age, storage and [backup verification](https://pbs.proxmox.com/docs/maintenance.html).
- **Before migration or schema change** pause writers, drain jobs, stop the engine and take a complete cold restore set. Preserve original SQLite files and any WAL/SHM sidecars together. Use verified self-contained backup copies in an empty destination, never mix stale sidecars with restored files. Verify integrity, foreign keys, record counts, balances, newest ledger, ownership and signatures offline.
- **Recovery drill** replace the container, reboot the VM, then restore to a clean isolated guest without the source disk. Keep the clone offline from providers and the original tailnet identity. Recover a paused research trial, validate the comparison and verify a missing state disk blocks boot. Measure actual downtime and data loss. Propose a 24-hour maximum ordinary backup age, a fresh cold backup for every planned move and a one-hour restore target. Never resume automatically from an older broker ledger.

**Stop** until an independent restore succeeds and the owner has the recovery procedure and keys.

## P3 · Transfer ownership once

1. Schedule outside market hours after daily evidence has settled. Pre-stage the same verified application version and matching frozen modules. Check outstanding orders, positions, in-flight jobs, token health, kill switches and backup space. Keep LIVE locked. Defer on unresolved differences.
2. Pause the original runs without changing their settings. Disable workstation automatic restart and timers, stop with `python -m scripts.services stop`, and verify no engine remains. Fence the source from broker access before activating the target. A copied database lease cannot fence another host.
3. Make the P2 cold backup and transfer it privately over Tailscale. Verify the manifest before starting the destination in maintenance mode. Compare all identities, locks, schema, holdings, pending work and Arena signatures. No secret material goes through CI.
4. After explicit cutover approval, activate just the destination. Check health, engine heartbeat, owner sign-in, Schwab data and token ownership, Webull paper reconciliation, provider status, dashboard, WebSockets, action sync, option recorder and Arena progress. Restore only previously active paper runs. Keep retired workstation automation disabled. Test a reconnect and observe the first close and next-day verification.
5. Roll back before any new writes by fencing the destination and restoring the original version and matched state. After writes, preserve the newest state, ledger, tokens and orders. Reconcile with venues before rollback or forward repair. Never roll a database backward over new activity or clear a safety lock.

**Later relocation** follows the same fence, cold export, transfer, verify and activate sequence. For a VM migration verify both disks follow the VM. For a fresh VM enroll a unique Tailscale node and recheck hostname, origin and callback settings. Never power up two active copies.

## P4 · Make each release a single reviewed action

The following command names are proposed interfaces. A push to main runs checks. A reviewed green commit becomes eligible for release.

1. `bullward deploy <commit> --plan` resolves the exact main commit, verifies CI for that SHA, builds or retrieves its immutable image in the homelab and displays a diff of schema, settings, frozen code and expected downtime. No inbound CI access, mutable latest tag, production checkout edits or homelab credentials on GitHub.
2. `bullward deploy <commit>` runs that preflight again under an exclusive deployment lock. Reject a failed gate, stale backup, missing mount, unsafe timing, open execution work or changed comparison signatures. For a fingerprint change, defer until a deliberate new comparison is approved. Never relabel old evidence. Test migrations on an isolated restore first.
3. Drain activity, take the matched backup, stop the old container, [recreate the app service](https://docs.docker.com/compose/how-tos/production/) with the pinned image and the same mounts, then check readiness in maintenance mode. Run migrations once. Activate exactly one engine after checks and record a release receipt. Use a brief planned interruption instead of overlapping trading engines.
4. `bullward status` shows release, engine owner, data freshness, last backup, disk headroom, research progress and last good deploy. `bullward rollback` restores the previous image only when schema and state are compatible. Otherwise remain in maintenance and follow P3 recovery. Exercise both paths on test data before the first real update.

**Done** when a frontend change reaches the private site in one approved action, a failed release leaves recoverable state, and both container replacement and a separate-host restore retain every P2 invariant.
