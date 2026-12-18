# Current project state

Updated: 2026-12-17 (about 23:00 ET)

## Where things stand

Branch `main` at `b26fc52` plus **uncommitted Prompt 76 work awaiting owner review** (do not commit without approval; some files are staged from the archive move, the rest unstaged). Untracked and left alone: `prompts/BIG.md`, `.vite/`. Schwab refresh token valid until about 2026-12-23 14:02 ET.

**Services:** `python3 -m scripts.services start|status|restart|stop` (servers run in their own session and survive chats). Backend `127.0.0.1:8001` (live feed on) and Vite `127.0.0.1:5175` restarted on the merged code at ~22:55 ET; `/api/health`, `/api/auth/current`, `/api/workspace` 200. The old local `.bullward-local/start-services.sh` delegates to the launcher (original kept as `.old`).

**Database:** live DB migrated to schema v9 (accounts tables) on that restart; no credentials yet, the Default profile stays passwordless. Pre-migration backup: `.bullward-local/backups/market-observations.pre-p76-v8.sqlite3` (v8, quick_check ok). Restore it if Prompt 76 is rejected, because v8 code refuses a v9 database.

## Prompt 76 (`prompts/76-services-training-accounts.md`) — all tasks merged into main, uncommitted

| Task | Who | Result |
| --- | --- | --- |
| A. Durable services, reload/multi-tab, Webull token opt-in | Codex → Antigravity (Codex hit its 5 h limit) | `scripts/services.py`, cross-tab poll lease (`pollLease.js`), backend-unavailable handling in `api.js`, SDK token pinned to `.bullward-local/webull-openapi/` and creation only via `scripts.verify_webull`; `/conf/` and `env.txt` git-ignored |
| B. `training/` review | Claude Sonnet 5.5 | moved to `archive/training/` (agents ignore `archive/`, root `.ignore`); open items in `docs/open-ideas.md`; outdated `training/AGENTS.md` deleted at owner request |
| C. Accounts and onboarding | Codex → Claude Opus 5.5 high | schema v9, `backend/auth.py` (scrypt, hashed sessions, HttpOnly cookie), `AuthScreen.vue`, `OnboardingWizard.vue`, `PortfolioSwitcher.vue` on every picker, Positions "All portfolios" |
| Review | Claude Opus (coordinator) | read every diff; fixes: FillAlerts polls hidden tabs too (desktop notifications), neutral backend-unavailable message, sign-in scrypt outside the write lock with dummy-salt timing |

Security follow-up (owner approved): the Webull notice was "accessed using the OpenAPI" (not OpenAI), unanswered, no rotation. Local Orca checkpoint refs holding a Dec 11 `env.txt` with real keys were deleted and pruned; no `.env` value remains in any Git object.

## Latest checks (combined main, ~22:45 ET)

- `pytest`: 1,138 passed, 279 subtests. `node --test src/*.test.js`: 147/147. Vite build OK. `git diff --check` clean.
- SmokeTest (`INVEST_SMOKE_BROWSER=/usr/bin/brave … -m scripts.smoke_test --workstation`): exit 0, 34 PASS (includes sign-up, onboarding, sign-in, passwordless fallback, All portfolios).
- Worker A: 4 headless tabs, 12 reloads + backend restart, 0 console errors or failed requests.

## Open items and owner decisions

- Owner review and commit approval for Prompt 76 (46 changed/new files; screenshots in `docs/screenshots/prompt-76-accounts/`). After the commit, remove child worktrees `svc-reload`, `training-archive`, `accounts-onboarding` under `workspaces/bullward/`.
- Not verified: real multi-tab sign-in/out sync and pop-out windows with the new switcher, Webull-paper rows in All portfolios with a live snapshot, Windows launcher detachment.
- Accounts are local-only: GET routes (preferences, positions) are not session-protected; no password reset; plain HTTP. Server/Proxmox move needs TLS and a real identity service (`docs/design-pipeline.md`).
- `scripts/check_gemini_live.py` is Windows-only; Wave 9 carry-overs (live market-hours paper exercise, restored runs not resending `params`, optional `beats_buy_hold` gate).

Older milestones are in `handoffs/archive.md` and `git log`.
