# Current project state

December 21, 2026 · Bullward trading workstation, checkout root `.`.

- **Branch & worktree:** `main` (uncommitted `autotrade_backend.md` Milestone 1 + Milestone 2 + all 7 Codex review fixes; `autotrade_backend.md` local edits preserved untouched; **no commit, merge, push, or deploy** without owner approval).
- **Services & live databases:** `bullward-backend-8001` and `bullward-frontend-5175` restarted on owner request (note: restart again after Codex review fixes if testing live); schema **v13** (zero migration; pre-v13 backups intact under `.bullward-local/backups/`).
- **Completed Milestone 1 & Milestone 2 (`autotrade_backend.md`) + Codex Review Fixes (3 High, 4 Medium):**
  - **High #1 (`analyzer_routes.py`):** `_authorize_portfolio` now fails closed (HTTP 503) on any `sqlite3.Error` before reading portfolio data; migrated analyzer HTTP test fixtures to `temp_db`.
  - **High #2 (`exits.py`):** `apply_target_adjustment` validates direction, step cap, cumulative caps, and near-target extension lock against the final rounded target, rejecting direction-reversing clamps (`code="direction_reversed"`).
  - **High #3 (`target_advisor.py`):** Carries pre-call exposure identity (`opened_at`, `entry_price`, `quantity`, `target`, `exit_plan`, `exit_state`) into CAS update (`code="stale_position_state"`) and rechecks the latest executable price inside the write transaction.
  - **Medium #4 (`paper_automation.py`):** Unified `_effective_max_position_pct` enforces Conservative 15% cap across stock sizing, `_option_plan`, and `_position_size_refusal`.
  - **Medium #5 (`analyzer.py`):** `history_is_stale` checks same-day intraday completeness against calendar `session_bounds` close (including half days such as 13:00 ET).
  - **Medium #6 (`quick_scanner.py`, `scanner_membership.py`, `ticker_ranking.py`):** Wired bounded timestamped option snapshots (`fetch_option_snapshots`, 12-cap, 4s timeout, 25s TTL) into live scanner ranking and membership for both `option_runs` and `mixed_runs`, with quote freshness gating.
  - **Medium #7 (`scripts/benchmark_automation.py`, `docs/verification.md`):** Fixed bar-open entry -> intrabar exit event order, added entry-bar stop regression, reran benchmark, and labeled 2025–2026 honestly as validation data.
- **Checks passed (post-Codex fixes):**
  - Full backend pytest: **1,374 passed, 283 subtests passed, 0 failed**.
  - Frontend Node tests: **190/190 passed**; `node --check scripts/workstation_browser.mjs` & `git diff --check` clean; Vite build **144 modules** (660ms).
  - Isolated Brave SmokeTests: **`--workstation` PASS** (rerun post-Codex), **`--standing` PASS**, **`--demo` PASS**.
- **Next step:** Independent Codex re-review of the updated diff (including untracked `backend/target_advisor.py`, `backend/ticker_ranking.py`, `scripts/benchmark_automation.py`, and new tests) before owner approval to commit, merge, or restart services.
