# Current project state

## Prompt 83 · Late Webull paper BUY

- Active worktree `p83-integration`, branch `soumetsu/p83-integration`, checkpoint `d8eb171`. Local main `6d29418`, observed origin/main `b26fc52`. Both checkpoints are local. All retained worker terminals released.
- Gemini re-review confirmed #2 and #4. Owner requested the remaining #5 fix after checkpoint. `backend/paper_automation.py` resets the closed position's trailing stop when a later BUY execution reopens it. Regressions in `backend/tests/test_run_pause.py`. Checks in `docs/verification.md`.
- Next review this separate change. #3 stale exit reference after a partial sale remains open. Owner deferred #1 and #6–8. No live services used. Back up and check both live databases before any v13 rollout.

## Prompt 83 · High review fixes

- Active checkout is `p83-integration` at `c95128f`. The owner narrowed this pass to findings 2–5. Verified the pre-review backup in `.bullward-local/p83/pre-neon-5hzvddir/` by restoring and comparing 71 tracked and 53 untracked paths and checking the three SHA-256 entries.
- Local reversal jobs now link only the sell they claim. Startup recovers exact durable tickets and fences ambiguous legacy dispatches. Paused books establish standing session equity, and cumulative Webull buy reports maintain protection while execution cost is pending.
- Final isolated pytest passed 1,309 tests and 283 subtests. Node passed 186 tests, Vite built 141 modules, and workstation, Demo and standing smoke passed. Comparison against the backup showed changes limited to nine in-scope source, test and documentation paths. See `.bullward-local/specs/p83-neon-verification.md` for findings and residual risks.

## Prompt 83 D3, E3 and Demo integration · 2026-12-20

- Worktree `p83-integration`, branch `soumetsu/p83-integration`, HEAD `c95128f`, observed `origin/main` `b26fc52`. Combined changes are uncommitted and unpublished for independent review. No workstation services were started here.
- Imported D3 and E3 source, tests, fixtures, UI, supporting prompts and verification records from the two worker trees at `591207e`. The coordinator's notes and existing numbered prompts are preserved. Include the untracked source, tests, prompts, and review screenshots when carrying the changes forward.
- Migrations use v10 for provider routing and quick scans, v11 for scanner membership and local fill provenance, and v12 for strategy selection, pause and recovery.
- Dashboard scanner membership feeds `run_symbols`. E3 selection uses current members and can read fresh numeric evidence owned by the portfolio profile. Fixed local scanner reversals reserve the exact position and recheck original fill provenance. E3's protective exits, Webull settlement and entry reservations continue through the exit engine and venue paths.
- All 183 Node tests passed. Vite built 132 modules with the runner config loader, with the existing chunk-size warning. The final targeted offline backend gate passed 338 tests and 39 subtests, including fresh and v9-upgrade v12 schema checks for both databases. The initial regression failures and successful rerun are recorded in `docs/verification.md`.
- Coordinator next step is cross-family review of the combined scanner, venue and exit paths. Before the first live v13 startup, take a SQLite backup into `.bullward-local/backups/`, verify `quick_check` and record the path. For rollback, stop the workstation, restore that backup and start matching code.
- Standing daily-loss defaults were approved December 20. Directional correlation and Compare remain separate.

## Demo follow-up

- Pre-Demo D3/E3 backup is in `.bullward-local/p83/pre-demo-wdnd_vzx/`. Reverse-apply check, archive byte checks and SHA-256 manifest passed.
- Enter Demo from Settings or credential sign-in and sign-up. `backend/demo.py` and bundled bars serve ephemeral replay through a separate API. The Vue shell remounts the workstation on exit and preserves the authenticated session and selection. Changes touch the router, frontend entry and account screens, smoke harness, tests, prompts and deployment notes.
- Targeted backend 197 tests and 8 subtests passed. Node 183 passed and Vite built 135 modules. Signed-out and authenticated Demo SmokeTest passed. Normal workstation SmokeTest passed with 29 browser, 7 chart and 4 SQLite checks. Both smoke runs stopped their fixture services.
- Demo sessions expire in memory and disappear at restart. The current deployment assumes a single API process or sticky routing for Demo. See `docs/verification.md`.

## Prompt 80 G · Standing automation

- Verified the pre-G combined backup in `.bullward-local/p83/pre-standing-6gpq828z/`, with a reverse patch check, 46 untracked file byte comparisons and SHA-256 checks.
- v13 adds standing portfolio and account session budgets, daily history, immutable settings versions, templates, exit settlements and forced-strategy records. New entry guards and venue cancellation paths preserve E3 protective exits. The desk includes standing history and controls.
- Task H contract is `backend.standing.lifecycle_state(run, now=None)`, returning `{"state": "running|waiting_open|paused|stopped", "next_open": ISO_UTC_or_null}`. Inputs are `enabled`, optional `paused_at` and optional `replay_start`. The same keys are present under `run` in the automation API. Portfolio summary and account-list surfaces are for H.
- Checks passed: targeted pytest 211 and 10 subtests, legacy-path follow-up 50 and 6 subtests, final standing/migration follow-up 18 and 4 subtests, Node 183, Vite 137 modules, workstation SmokeTest 30 browser/7 chart/4 SQLite, and dedicated standing smoke with four desktop/portrait light/dark screenshots in `.bullward-local/p83/g-screenshots/`. Fixture services stopped.
- G report: `.bullward-local/specs/p80-G-verification.md`. Daily returns use sampled portfolio equity, which also reflects manual trading. Fee and cost-drag values remain unavailable from the current fill sources. News and volatility switching are evaluated on the scheduled Tier-2 cadence. Prompt 82 review, real-money routing and the full post-H gate remain outside this dispatch.

## Prompt 80 H · Portfolio indicators and account list

- Workspace summaries and automation counts are scoped to the selected profile. The backend uses G's lifecycle helper and retains the legacy ticker fields. Protected portfolio reads require the matching primary session. The browser keeps the local passwordless profile flow and Demo stays separate.
- Shared badges cover portfolio switchers and their native options, Dashboard cards, Paper portfolios, the drawer/account settings, order and position surfaces, the Analyzer switcher, and Welcome back. The automation desk list navigates between enabled portfolios.
- Final isolated checks passed: 1,302 pytest tests and 283 subtests, 186 Node tests, Vite 141 modules, workstation SmokeTest 31 browser/7 chart/4 SQLite, Demo, and standing. Fresh v13 matched v9 and v12 upgrades for primary and bars. All fixture services stopped.
- H report: `.bullward-local/specs/p80-H-verification.md`. The four final screenshots are in `.bullward-local/p83/h-screenshots/`. Independent review and the live backup remain with the coordinator.
