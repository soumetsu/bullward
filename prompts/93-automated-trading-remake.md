# Prompt 93 · Automated Trading Remake, UX Overhaul & Guided Investing (93A–93D)

December 27, 2026. Approved multi-phase implementation and Orca orchestration plan following the independent audit in `docs/automated-trading-review.md` (Prompt 91).

---

## Objective

Remake Bullward's automated trading system into a disciplined, verifiable, brokerage-grade platform organized around three clean modes:

1. **Active (24h+ Multi-Sleeve) — New Default (Equities & ETFs Primary; Options Off by Default):** A pure-Python portfolio allocator combining **Cross-Sectional Momentum + Volatility Targeting** (with automatic defensive T-bill rotation) and **Sector-Relative Residual Mean Reversion**, gated by **aggregate portfolio stop-risk caps (4% / 7% / 10%)**, wider swing stops (**2.5–3.0× ATR**), sleeve-specific deterministic take-profit/scale-out/trailing exits, a **scheduled 2-trading-day earnings/FOMC blackout**, **durable SQLite news + local FTS5 context RAG**, and **24-hour minimum signal-churn holds** (which hard stops and adverse-news risk exits always override). Includes an explicit **opt-in** experimental multi-day Options sleeve (off by default, 30–60 DTE, 0.55–0.70 delta, wide 40%–50% premium stop or full-premium sizing, until chain-level backtesting exists).
2. **Guided Investing — Low-Priority Final Phase (Prompt 93D):** A calm, Merrill-style passive index-fund and bond allocation mode (`VTI`, `VXUS`, `BND`, `SGOV`) with 4 risk tiers, drift-band (±5%) + quarterly rebalancing, automatic contribution deployment, and zero AI calls or stop-loss noise (paper portfolios first; blocked on LIVE).
3. **Legacy (Scalp / Intraday / Options) — Quarantined & Repaired:** Preserved behind an explicit Legacy toggle after fixing every P0/P1 ownership, execution, parity, and evidence defect identified in `docs/automated-trading-review.md`.

Additional deliverables:
- **Fast Historical Behavioral Replay** over real cached Schwab `1d` bars + archived news timestamps (opt-in milestone check to observe how allocation, stops, risk caps, and defensive rotation behave across historical regimes — not a future-profit guarantee).
- **Live Parallel Shadow Arena** running Python-only Champions side-by-side against news/RAG/AI challengers on the same live feed, with offline Champion/Challenger promotion reports and **zero autonomous live rule/prompt self-editing**.
- **Full Automation UX Overhaul** across Paper and Live Automation: **Active / Guided / Legacy** mode switcher, terse brokerage-terminal copy (percentages not raw decimals; zero "Python ranks...", "paid calls", "your backend keys", or robotic jargon), 18+ micro-accordions consolidated into **one Technical Details drawer**, and `?` explain icons upgraded to **instant local glossary popovers** with an optional `"Ask AI"` link.

---

## Safety & Hard Invariants

- **Real-money execution stays hard-locked:** `LIVE_EXECUTION_ACTIVATION_ALLOWED = False` and `LIVE_AUTOMATION_ACTIVATION_ALLOWED = False` in `backend/live_execution.py` remain `False` across all phases.
- **Database schema (`v18 → v19`):** Consolidated into one atomic migration in `backend/database.py`. Before `v19` touches the live database, back up both SQLite files to `.bullward-local/backups/market-observations.pre-p93-v18*.sqlite3`, rehearse `v18 → v19` on isolated copies (`quick_check = ok`, `foreign_key_check = 0`, v18 table digests preserved), and obtain explicit owner approval before merging into `main` or restarting services.
- **Pure Python stdlib:** Zero new heavy scientific packages (`numpy`/`pandas`) added to `backend/requirements.txt` unless profiling proves a bottleneck and receives separate owner approval.
- **Account guards:** Every new or changed write route uses `require_profile_write`, `require_book_write`, or `require_run_write` in `backend/auth.py`.
- **`archive/` is off limits.** Never read, search, or modify `archive/`.

---

## Orca Orchestration, Model Roster & Strict Agent Guardrails

### Topology & Rhythm
- **Integration worktree:** `p93-autotrade-remake` on branch `soumetsu/p93-autotrade-remake`, branched from `main`. Keep the `main` checkout frozen (it serves the running `8001`/`5175` services).
- **One Writer Per Worktree:** Isolated Orca child worktrees split by non-overlapping file ownership. Workers never commit; only the Coordinator integrates reviewed diffs onto `soumetsu/p93-autotrade-remake` and runs phase gates.
- **Approval Gates:** Local reviewed checkpoint commits allowed on `soumetsu/p93-autotrade-remake` after cross-family review + passing gate. **Explicit owner approval required before every `main` merge, push, or live DB migration.**
- **Test Rhythm:** Targeted tests only while working; full verification gate once per phase boundary + opt-in Fast Historical Behavioral Replay at 93B/93D.

### Model Assignment

| Role | Model | Effort | Scope | Mandatory Reviewer(s) |
|---|---|---|---|---|
| **Coordinator** | Antigravity Gemini Neon | High | Specs, worktree isolation, integration, gates, handoffs | Owner at every merge/migration gate |
| **Core Trading, Risk & Parity Writer** | Codex (`gpt-6.2-sol`, Fast off; never `gpt-5.6-sol`) | High | P0/P1 safety/parity fixes, `live_automation.py` P0s, `multi_sleeve.py`, aggregate risk caps, `database.py` v19 | Antigravity Gemini Neon (High) |
| **Scoped Parallel Backend Writers** | Claude (`claude-opus-5-6` / `claude-sonnet-5-6`) | High / Medium | Durable SQLite news/FTS5 RAG, `event_calendar.py`, `historical_replay.py`, `shadow_arena.py`, `guided_investing.py`, 3 small handoff fixes | **Mandatory non-Claude review:** Codex (`gpt-6.2-sol`) + Antigravity Gemini Neon (High) |
| **Frontend UX Writer** | Claude (`claude-sonnet-5-6` / `claude-opus-5-6`) | Medium | Automation UX copy scrub, mode switcher, Technical Details drawer, `ExplainButton.vue` popover, `GuidedInvesting.vue` | Codex (`gpt-6.2-sol`) or Antigravity Gemini Neon (High) + SmokeTest wide-font check |

*(Never use `claude-fable-5-2` or `gpt-5.6-sol`. Route Claude workers through direct `--agent claude` where usage is low/2×, keeping Antigravity focused on `gemini-4-neon-high`.)*

### Balanced Guardrails for Claude & All Workers
1. **Hard Safety Fences (Non-Negotiable):**
   - Never touch `LIVE_EXECUTION_ACTIVATION_ALLOWED`, `LIVE_AUTOMATION_ACTIVATION_ALLOWED`, `.env`, token files, broker write transports, or `archive/`.
   - Never modify `backend/requirements.txt` or `frontend/package.json` without explicit owner approval.
   - Strict **file-ownership allow-list** per worker spec; edits outside listed files are rejected at review.
2. **Stop-on-Blocker Rule (Anti-Reward-Hacking):**
   - Specs explicitly avoid punitive "must pass at any cost" phrasing. If a test fails, an invariant breaks, or a spec assumption conflicts with code, **STOP and report the exact failure and root cause.** Never weaken assertions, mock out the system under test, swallow exceptions, or invent workarounds to appear green.
3. **Verifiable Claims & Anti-Slop Review Checklist:**
   - Every worker summary must include exact modified file paths, raw command outputs for checks run, and edge cases not covered.
   - Non-Claude reviewers explicitly audit for swallowed `except Exception`, weakened tests, hallucinated file/line claims, fabricated fills/metrics, missing auth guards, and verbose/AI-slop UI copy.

---

## Phase Breakdown

### Prompt 93A — Foundation, P0/P1 Safety & Parity Fixes, Unified DB `v18 → v19` & 3 Small Handoff Fixes

- **Worktrees:** `p93a-core-fixes` (Codex `gpt-6.2-sol` High) + `p93a-small-fixes` (Claude Sonnet 5.6 Medium).
- **Unified Schema `v18 → v19` (`backend/database.py`):**
  - Extend `horizon` CHECK on `automation_run_settings` and `strategy_scorecards` for `'multi_sleeve'` and `'guided'`, plus `mode` (`'active' | 'guided' | 'legacy'`).
  - Add tables: `news_articles`, `news_article_tickers`, `news_coverage`, `news_verdicts`, `news_fts` (FTS5), `position_theses`, `arena_experiments`, `arena_runs`, `arena_equity_points`, `guided_plans`, `guided_rebalance_proposals`, `distributions`.
- **P0/P1 Repairs:**
  1. **Lot ownership (`signal_core.py`, `paper_automation.py`):** Stop selling unmanaged/manual shares on bearish crossover; cap `_exit_quantity` strictly at the run's assigned unsold managed balance less pending sells; update legacy regression test.
  2. **Pre-flatten working buy cancellation (`venues.py`, `standing.py`):** Cancel working automated stock BUYs at the earliest entry cutoff before flatten; reconcile late partial fills racing cancels before reporting flat.
  3. **No fabricated local option fills (`paper_automation.py`, `venues.py`):** Stop booking stale forced local option exits at `price = limit`; keep position in `unresolved_exit` with separate request/mark records until a qualifying quote or venue fill confirms execution.
  4. **Intraday regime-exit parity (`sweep.py`, `backtest.py`, `indicators.py`, `signal_core.py`, `exits.py`, `live_automation.py`):** Share one causal ADX(14, 22) regime input across backtest, paper, and live; bump `ENGINE_RULES = 3 → 4`.
  5. **Locked `live_automation.py` P0s (locks remain `False`):** Protect every confirmed filled share immediately on partial fills during `opening`; escalate rejected protection with backoff instead of silently stopping after 3 rejections; separate Kill New Risk (preserves stops/flattening) from Halt All / Emergency Liquidate.
  6. **`trades * folds` bug (`recommend.py:527`):** Compare summed `trades < min_trades` directly plus a separate distinct-fold coverage check.
  7. **Exact-interval evidence (`strategy_selection.py`):** Require exact-interval cards (`_same_interval == True`) for automatic qualification; show cross-interval cards only as research leads.
  8. **Metric hygiene (`backtest.py`, `scorecard.py`):** Add daily-return Sharpe/Sortino, risk-free cash yield comparison, and LTCG vs. short-term tax benchmark clarity.
  9. **Legacy quarantine:** Gate `scalp`, `intraday`, and legacy `options` behind an explicit `legacy_mode` flag; default new runs to `active` (24h+).
- **3 Small Pending Handoff Fixes (`p93a-small-fixes`):**
  - `frontend/src/components/Analyzer.vue`: preserve pending Analyze click while portfolio watcher finishes loading.
  - `scripts/workstation_fixture.py`: anchor "today's" fixture order timestamps to the current ET session (fixes post-midnight SmokeTest failure).
  - `scripts/workstation_browser.mjs`: wait for menu re-enable in `"news fallback restored"` before making the second change.

### Prompt 93B — ≥24h Multi-Sleeve Engine, Durable News/Event/FTS5-RAG & Fast Historical Behavioral Replay

- **Worktrees:** `p93b-multi-sleeve` (Codex `gpt-6.2-sol` High) + `p93b-news-rag-replay` (Claude Opus 5.6 High).
- **Expanded Universe (`backend/universe.py`):** Add 11 Sector ETFs (`XLK, XLF, XLE, XLV, XLI, XLY, XLP, XLU, XLB, XLRE, XLC`) + Defensive/Cash ETFs (`SGOV, SHY, TLT, GLD`) alongside `SPY, QQQ, IWM` and curated large-cap equities; remove `"Reviewed First"` gold favoritism while keeping Tier-0 open-position priority.
- **Multi-Sleeve Allocator (`backend/multi_sleeve.py`, `risk.py`, `exits.py`):**
  - **Macro Regime Scalar:** 20d/60d realized vol + `SPY` trend/breadth automatically rotates unused capital into `SGOV`/`SHY` during high-vol/downtrend regimes.
  - **Sleeve 1 — Core Cross-Sectional Momentum + Volatility Targeting (~65% budget):** Multi-horizon risk-adjusted momentum (`3m + 6m + 12m` skipping last 5 trading days), inverse-vol sizing to target annualized vol (**12% Conservative / 18% Balanced / 24% Aggressive**, adjustable in Advanced). Exits: **2.5–3.0× ATR** initial hard stop, **partial scale-out (25%–33% at +2.5R/+3.0R)**, **break-even stop move at +1.5R**, and **3.0× ATR trailing stop** + momentum rank exit (after 24h floor).
  - **Sleeve 2 — Sector-Relative Residual Mean Reversion (~35% budget):** Idiosyncratic 3–5d pullback vs. sector ETF & `SPY` while above 150/200d trend and clear of earnings/adverse news. Exits: **2.5× ATR** hard stop and explicit deterministic take-profit on **mean reversion** (close ≥ short EMA / sector z-score ≥ 0) **or +2.0R / +2.5 ATR**, whichever comes first.
  - **Optional Multi-Day Options Sleeve (OFF by Default — Explicit Opt-In Only):** Marked experimental until chain-level testing exists; routes qualifying signals to liquid **30–60 DTE, 0.55–0.70 delta** single-leg contracts sized with **wide 40%–50% premium stops or full-premium risk budgeting**, mandatory 1-day-pre-expiry flatten, zero 0DTE.
  - **AI Target Adjustments (`target_advisor.py`):** Off on Champion by default; tested in Shadow Arena first (clamped by `TargetAdjustmentPolicy`).
  - **≥24h Minimum Hold Floor:** Blocks signal-churn exits inside 24h (`position_theses.min_hold_until`); **hard stops, trailing stops, and material adverse news/event exits ALWAYS override immediately.**
  - **Aggregate Open Stop-Risk Cap:** Total open + working-buy stop risk capped at **4% Conservative / 7% Balanced / 10% Aggressive** (adjustable in Advanced).
  - **Earnings/FOMC Blackout:** Block new single-stock entries within **2 trading days** before scheduled earnings or FOMC (explicitly distinguishing `verified_clear` vs. `calendar_unavailable`).
- **Durable News, Event Calendar & FTS5 RAG (`news_store.py`, `event_calendar.py`, `rag_context.py`, `news.py`, `news_watch.py`, `ai_router.py`, `decisions.py`):**
  - Persist Massive headlines, `insights`, and restart-safe `news_verdicts` to SQLite + `news_fts` (FTS5).
  - Built-in FOMC schedule + earnings calendar store (`event_calendar.py`).
  - Strictly causal local FTS5 context retriever (`published_utc <= as_of_utc`) for Tier-2 news/catalyst judgment.
  - Fix DeepSeek payload allow-list (`ai_router.py`) and skip redundant Reviewer call when Analyst returns `wait` (`decisions.py`).
- **Fast Historical Behavioral Replay (`backend/historical_replay.py`, `scripts/behavioral_replay.py`):**
  - Bar-stepped multi-year daily replay over real cached Schwab `1d` bars + archived news timestamps via `ProcessPoolExecutor`, exercising the real `multi_sleeve.py`, `risk.py`, `exits.py`, and `event_calendar.py` logic. Opt-in milestone verification only (not part of default pytest).

### Prompt 93C — Live Parallel Shadow Arena & Full Automation UX Overhaul

- **Worktrees:** `p93c-shadow-arena` (Claude Opus 5.6 High) + `p93c-ux-overhaul` (Claude Sonnet 5.6 Medium).
- **Live Parallel Shadow Arena (`backend/shadow_arena.py`, `backend/arena_routes.py`):**
  - Evaluates the Frozen Champion alongside up to 4 isolated virtual challengers (e.g., Python-only baseline, News/RAG challenger, bounded AI target-advisor challenger) on the exact same live quotes and news stream with zero look-ahead bias.
  - Offline Champion/Challenger report (`GET /api/arena/report`) comparing paired daily returns, drawdown, turnover, skipped winners vs. avoided losses, latency, and API spend. Human-only promotion gate; zero autonomous live self-editing.
- **Full Automation UX Overhaul (`frontend/src/components/` & `frontend/src/`):**
  - Clean **Active (24h+) · Guided · Legacy** mode switcher.
  - Calm brokerage-terminal default view: status, mode/risk, active sleeves/holdings, portfolio heat (`Open stop risk: X.X% / 7.0% cap`), P&L, next action.
  - Consolidate 18+ micro-accordions into **one Technical Details & Advanced drawer**.
  - Scrub all verbose/AI-slop/internal copy across Paper and Live Automation (`AutomationDesk`, `Recommendations`, `Scorecard`, `StandingAutomation`, `AutomationAdvanced`, `UniversePicker`, `PaperAutomation`, `LiveAutomation`, `LiveAutomationRun`); show percentages/bps/seconds instead of raw decimals; fix dark-mode hardcoded light hex colors.
  - Upgrade `ExplainButton.vue` + `explain.js` to **instant local glossary popovers** with an optional `"Ask AI chat →"` link.
  - Preserve all SmokeTest `data-testid` hooks, black dark mode, green Buy / red Sell, and `wide-fonts.conf` layout.

### Prompt 93D — Guided Investing (Low-Priority Final Phase)

- **Worktree:** `p93d-guided-investing` (Claude Sonnet/Opus 5.6).
- **Backend (`backend/guided_investing.py`, `backend/guided_routes.py`) & UI (`frontend/src/components/GuidedInvesting.vue`):**
  - 4 ETF/bond tiers (`VTI`, `VXUS`, `BND`, `SGOV`): Conservative (30/10/45/15), Moderate (45/15/30/10), Growth (60/20/15/5), Aggressive (70/25/5/0).
  - Whole-share drift-band (±5%) + quarterly rebalancing + automatic cash-contribution deployment to underweight targets; distribution/yield crediting via `distributions`; zero AI calls, zero stop-losses; paper portfolios first (explicitly blocked on LIVE).

---

## Verification Gates (Per Phase Boundary)

1. **Targeted tests** while coding (`pytest -q ...`; Node tests under `systemd-run --user --scope -q -p MemoryMax=3G -p MemorySwapMax=0 timeout 60 node --test ...`).
2. **Cross-family adversarial review** before integrating/merging each phase (mandatory non-Claude review on every Claude diff).
3. **Full phase gate:** `gate2.sh` + `scripts.check_*`, all capped Node tests, Vite build, SmokeTest (`--workstation`, `--standing`, `--demo`, `--voice-auto`, plus `--workstation` under `wide-fonts.conf`).
4. **Opt-in Historical Behavioral Replay** at 93B & 93D:
   - `python -m scripts.behavioral_replay --mode active --years 5 --symbols-preset multi_sleeve`
   - `python -m scripts.behavioral_replay --mode guided --tier moderate --years 5`
5. **v18 → v19 DB backup & isolated rehearsal** before 93A merges to `main`.
