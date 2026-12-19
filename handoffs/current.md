# Current project state

Updated: 2026-12-18 22:20 ET. **The owner is switching this coordinator chat to Codex `gpt-6.2-sol`** because the Claude plan is nearly used up. Antigravity's Claude is out until 2026-12-25 07:03 ET.

**Codex coordinator, start here:**
1. Read `AGENTS.md`, this file and `handoffs/coordinator-notes.md` (the owner's standing rules: models, Orca commands, stash safety, test rhythm, UI style).
2. Check `git status`.
3. Run `orca orchestration run-use run_f665cb0f3b56`.

**State: wrapped up (owner, 16:40 ET).** All workers have finished and nothing is running. Leftover work below is noted for later or to be dropped; start nothing until the owner asks.

## Workers (Orca run `run_f665cb0f3b56`). Nothing is merged; all changes are uncommitted in the worktrees.

| Worktree (`/home/henry/orca/workspaces/bullward/…`) | Contents | State |
| --- | --- | --- |
| `p78-deepseek` | D (router, DeepSeek routes, schema v10), D2 (Chat/Ask-chart UX), D3 (Prompt 81 go-live: review fixes, quick scanner, live check passed on all 5 routes for about $0.0003) | **D3 done** (full gate passed: 1185 pytest + 279 subtests, 175 node, Vite, SmokeTest). Report: `.bullward-local/specs/p78-D-verification.md` |
| `p78-auto-strategy` | E (AI-selected strategies, v10 → renumber **v11**), E2 (pause/resume), E3 (fixes for the E review's 4 critical and 7 important findings) | **E3 done, partly.** Focused gate passed (266 pytest + 31 subtests, 155 node, Vite, SmokeTest desktop and 390px); no clean full pytest run yet. Report: `.bullward-local/specs/p78-E-verification.md` |
| `p79-compare-ux` | F (compare with indexes and small chart/dashboard features; Gemini review: 1 critical, 7 important) | F2 fixes **not started** (spec `.bullward-local/specs/p79-F2-review-fixes.md`) |

- Worker reports are Orca mail (`orca orchestration inbox --run run_f665cb0f3b56`). Worker terminals have been released.
- **E3 left over** (review finding numbers):
  - #2: a test for concurrent different-strike Webull entries, and a test racing an option reversal against its protective stop.
  - #3: a deterministic dispatch-versus-pause test.
  - #7: race coverage.
  - #5: reversal signals that arrive while paused, and an option reversal test case.
  - #9: incremental live indicators.
  - #10: setting the baseline at resume time, plus a dedicated regression test for older runs.
  - Then a clean full pytest run on its own.
  - Not verified against the broker: Webull acceptance and cancellation races; reconciling a partial SELL at final status.
- **D3 left over:**
  - cross-model review;
  - integration with E's order-path changes;
  - a browser assertion for the saved-429 case (finding 11);
  - live tool-conversation and paper-route coverage;
  - the scanner panel on the Live chart (it is on the Dashboard only).
- **D3 edited `backend/paper_automation.py` despite the scope note.** It added a deterministic scanner-exit path that routes a sell with no AI decision (`decision_id=None`), to fix critical finding 1. This is an order-path change that overlaps E3. The Gemini review must check it, and the merge must reconcile it with E3's exit rules (only positions the automation opened, exact position).
- D3 also edited `handoffs/current.md`, `handoffs/archive.md` and `prompts/81-…` in its worktree. Keep main's versions at merge.
- **Shared stash:** `e3-rebase` and `d3-rebase` are shared by all worktrees. Exact refs only, and drop them only after the merge.

## Where things stand

- **Main:** not pushed. The last commit adds prompts 80–82, the preferences entries and these handoff files (owner approved). Leave the untracked `prompts/BIG.md` and `.vite/` alone.
- **Services: down since the machine rebooted at 17:10 ET.** The launcher's transient systemd units do not survive a reboot.
  - Start with `python3 -m scripts.services start` when the owner wants them.
  - The SPY scalp automation on the Webull paper portfolio is still enabled and will trade at the next open once the backend runs.
  - Follow-up: make the units persistent (installed and enabled user units, plus linger) and note it in `Proxmox/migration-plan.md`.
- **Database:** live DB at schema v9. Before the first restart on merged code, back it up to `.bullward-local/backups/market-observations.pre-p78-v9.sqlite3` and run `quick_check`.
- **Schwab:** refresh token valid until about 2026-12-23 14:02 ET.
- **Quotas:** Gemini about 11% weekly. DeepSeek $10 available (D3 spent about $0.0003).

## Next steps when resumed, in order

1. Gemini 4 Neon high, read-only: review E (with E2 and E3 as the focus), then D3. AGENTS.md requires a cross-family review before merge.
2. F2 on Codex 6.1-sol, or 6.2-sol at medium since it is mostly UI.
3. Merge D, then E (renumber to v11), then F.
   - Expected conflicts: `scanner.py` and `paper_automation.py` (D3 and E2/E3), `main.py`, `database.py`, `App.vue`, smoke scripts and docs.
   - Back up the DB, run the full gate, then `scripts.services restart`.
   - Live check: providers health, scanner, desk, chat, compare.
   - Ask the owner to approve the commit.
4. **Prompt 82, daily automation review** (planned today).
   - Specs: `.bullward-local/specs/p82-I-daily-review-backend.md` (Codex 6.2-sol high) and `p82-J-daily-review-ui.md` (6.2-sol medium).
   - It takes over Prompt 80's day entry and history. Recommended to build before Prompt 80.
   - Owner to confirm: AI provider for the review (OpenAI recommended), and whether lessons feed selection automatically.
5. **Prompt 80, standing automation** (G and H specs ready). The owner still has to confirm the defaults.

## Found in today's Webull paper run (open; Prompt 82's flags should catch these)

- **The run:** scalp automation `0a5f485a`, 10 option round trips, about −$18.7k before fees. The Dec 16 AVGO stock take-profit added about +$20.6k. Net about +$1.9k.
- **Exit plans did not follow the scalp profile** (still true after E3: `option_strategy.py` `EXIT_DEFAULTS` 35/50/20). Option exit plans used fixed 35% stop / 50% target / 20% trail instead of the profile's ATR stop/target. Holds ran 14–78 min against the profile's `max_hold_bars=12`, and `time_cutoff` was set to the expiry day (Dec 21 15:30), not session close.
  - Every exit was a trailing stop. The 20% trail sits inside the 35% stop that sizing used.
- **Correlated entries:** four bullish entries in the same second at 3:24 PM.

## Open items

- Reminder until built: spoken alerts (voice setting that reads alerts aloud; Gemini voice code kept).
- `pydantic` is not pinned in `requirements.txt`.
- Pending owner decision: may automations add or drop tickers from the scanner? For now it only suggests.
- Not verified: multi-tab sign-in sync, pop-outs with the switcher, Windows launcher detachment. Accounts are local-only (see `Proxmox/migration-plan.md`).

Older milestones are in `handoffs/archive.md` and `git log`.
