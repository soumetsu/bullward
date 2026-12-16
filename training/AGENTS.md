# Bullward · Next-Generation Agent Instructions (`AGENTS.md`)

> **Purpose:** Reference copy of the modernized `AGENTS.md` architecture & trading rules (now active at root `AGENTS.md` on `main`). Encodes architectural invariants, microstructure realism, and multi-agent collaboration rules learned from the 65-prompt retrospective.
>
> **Companion References in This Folder:**
> - [ISSUES_AND_SOLUTIONS.md](./ISSUES_AND_SOLUTIONS.md) — Root-cause audit (`file:line`), Webull/Schwab engineering fixes, backtest teardown, and 3 worked multi-horizon trading algorithms.
> - [MULTI_MODEL_WORKFLOW.md](./MULTI_MODEL_WORKFLOW.md) — How to coordinate **Antigravity (Gemini)** and **OpenAI (Codex)** across parallel worktrees and subagents in Orca IDE.
> - `visuals/` — Four interactive HTML diagrams/simulators (`01-architecture-current-vs-target.html`, `02-aapl-backtest-microstructure-reality.html`, `03-broker-and-market-data-matrix.html`, `04-three-horizon-strategy-explorer.html`).

---

## 1. Workspace Portability & Change Discipline

- **Repo-Relative Paths Only:** Treat the active Git worktree root (`.`) as the project root. Never hardcode OS-specific paths (`C:\...` or `/home/...`), `npm.cmd`, or PowerShell-only scripts in source, tests, or docs—commands must run cleanly on Linux (Orca IDE), Windows, and GitHub Actions CI.
- **Inspect Before Editing & Review Before Committing:** Check `git status` and inspect affected modules before editing. Present changes and verification output to the owner before creating any Git commit.
- **Keep Context Lean (No Append-Only Bloat):**
  - `handoffs/current.md` must stay **under 80 lines** and describe *current state only* (active branch, running services, open blockers, next concrete step). Overwrite obsolete history; Git history preserves past handoffs.
  - Separate **architecture/product specs** (`docs/design-pipeline.md`, updated in place so stale sections are deleted) from one-off UI bugfixes.

---

## 2. Environment, Dependencies & Credentials

- **Python & Node Environments:** Use a project-local virtual environment (`.venv` via `uv` or `python -m venv .venv`) and `frontend/package-lock.json` (`npm ci`). Every imported package must be declared directly in `backend/requirements.txt` (do not rely on transitive dependencies of unused packages like `yfinance`).
- **Pre-Approved Core Stack vs. Approval Gate:**
  - Standard async/quant primitives (`httpx`, `websockets`, `exchange-calendars`, `numpy`, `pydantic`, `pytest`) are preferred over reinventing unpooled stdlib `urllib`/`HTTPSConnection` clients or hardcoded single-year calendars.
  - Before installing *new* packages or changing manifests/lockfiles, state the package, version, purpose, and affected files, and obtain owner approval.
- **Secrets & Venue Safety:**
  - Never write API keys, secrets, OAuth tokens, or account IDs into code, prompts, logs, tests, or Git. Read credentials strictly from process environment variables or the git-ignored `.env`.
  - Default all new execution code to **local paper simulation or sandbox** behind explicit venue flags. Live brokerage order routing (Webull production or Charles Schwab production) requires an explicit owner opt-in gate, hard risk limits, and kill-switch verification.

---

## 3. Non-Negotiable Architecture & Trading Engine Rules

1. **Server-Side Execution Engine (Never Run Bots in a Browser Tab):**
   - All automated strategy evaluation, order routing, and stop/bracket monitoring must run inside a persistent **FastAPI/Python server-side async loop** (`TradingEngine`).
   - Vue components (`AutomationDesk.vue`, charts) are **stateless observers and control surfaces** connected via a multiplexed WebSocket. Closing, minimizing, or refreshing a browser tab must never freeze (`requestAnimationFrame` throttling) or terminate an active server strategy unless the user clicks **Stop / Flatten**.
2. **Two-Tier Fast/Slow Intelligence (Zero LLMs in the Hot Path):**
   - **Tier 1 — Deterministic Fast Loop (`< 50 ms`):** Tick/quote ingestion, candle/indicator ring buffers, NBBO liquidity & spread gates, volatility/stop-distance position sizing, order routing, and intrabar OCO/trailing/time exits run in pure Python with **zero LLM calls and zero browser PNG screenshots**.
   - **Tier 2 — Asynchronous AI Supervisor (Out-of-Band):** OpenAI / Gemini agents run asynchronously (every 5–15 min, pre-session, or on 1h/Daily swing candidates) to classify market regime (`TREND`, `RANGE`, `EVENT_RISK`), check macro/earnings catalysts, audit portfolio correlation/Greeks, and write structured `RegimeState` directives read by Tier 1 in memory. Keep `FrozenChartCapture` PNG vision strictly for user-initiated analysis, post-trade audits, and chat.
3. **Centralized SQLite Schema & Concurrency:**
   - Enable `PRAGMA journal_mode=WAL;`, `PRAGMA synchronous=NORMAL;`, `PRAGMA foreign_keys=ON;`, and `PRAGMA busy_timeout=5000;` on SQLite connections.
   - Maintain **all** database DDL (`CREATE TABLE`, `CREATE INDEX`, migrations) in a single startup migration module. **Never** run `CREATE TABLE IF NOT EXISTS` or `ALTER TABLE` inside live HTTP/WebSocket handlers or background 1-second loops.
   - Never run O(N) full-history table scans (`SELECT * FROM observations` from genesis) inside a `BEGIN IMMEDIATE` write transaction or 1-second WebSocket poll; maintain incremental in-memory state / watermarks (`after_id`, `minute >= window_start`).
4. **Market Microstructure, Liquidity & Risk Invariants:**
   - **Preserve Level 1 Quotes:** Store and propagate `bid`, `ask`, `bid_size`, `ask_size`, `last_price`, `quote_time_ms`, and `received_at_ms`. Never strip `bid`/`ask` from broker snapshots.
   - **Strict Timestamp & Delay Gates:** Reject automated entries if quote age exceeds strategy thresholds (e.g., `> 2s` for 0DTE/scalping) or if option quote timestamps diverge from underlying spot timestamps (`|t_opt - t_spot| > 1s`). **Never** trade 15-minute delayed sandbox option quotes against real-time underlying spot prices.
   - **Liquidity & Spread Gates:** Every automated equity and option strategy must enforce maximum spread (`(ask - bid) / mid` or `spread / ATR`) and minimum option Volume / Open Interest before generating an order.
   - **Risk-Based Position Sizing & Mandatory Exits:** Size positions by dollar risk and stop distance (`floor((Equity * Risk_Pct) / ((Stop_Dist + Slippage) * Multiplier))`), never arbitrary fixed share counts (`1x` / `3x`). Every automated entry must attach an explicit **hard stop-loss, profit/trailing rule, and time/EOD cutoff** (mandatory `15:30–15:45 ET` flatten for 0DTE options).
   - **Multi-Calendar Support:** Use `exchange_calendars` (e.g., `XNAS`/`XNYS`) for multi-year regular, early-close, holiday, and extended sessions (replacing hardcoded single-year `2026` checks).
5. **Realistic Backtesting Standards:**
   - Backtests must charge realistic **bid-ask spread crossing, latency/volatility slippage, and per-share/per-contract regulatory & broker fees**, evaluate intrabar `High`/`Low` against stops (conservative stop-first tie-breaking), and report **Net P&L, Cost Drag %, Max Drawdown, Profit Factor, Expectancy ($R$), Win Rate, Sharpe/Sortino, and Out-of-Sample / Walk-Forward results**.

---

## 4. Verification, SmokeTest & AutoLoop

- **Unit & Quant Checks:** Every indicator, sizing formula, liquidity gate, and OMS state transition requires deterministic unit tests (`pytest` / `scripts/check_*.py`) covering edge cases (crossed NBBO, stale quotes, partial fills, T+1 settled cash, 0DTE afternoon cutoff, broker 429/timeout fences).
- **SmokeTest:** One repeatable command (`python -m scripts.smoke_test --workstation`) starts isolated backend/frontend instances against a disposable SQLite DB, exercises the real UI in a headless Chromium browser, and verifies rendered UI state against SQLite records.
- **AutoLoop:** When a check fails, diagnose root cause, apply the smallest clean fix within scope, and re-verify (stopping on pass, after 5 cycles, or when user approval is needed).

---

## 5. Multi-Model Collaboration in Orca IDE (Antigravity + OpenAI Codex)

When splitting tasks across models (see [MULTI_MODEL_WORKFLOW.md](./MULTI_MODEL_WORKFLOW.md)):
- **Isolate Parallel Code Edits in Child Worktrees:** Never have two coding agents edit the same working tree simultaneously. Use Orca child worktrees (`--worktree new-child`) or Antigravity branched subagents (`Workspace: "branch"` / `"share"`) and merge after verification.
- **Assign Models by Strength:**
  - **Antigravity (Gemini Pro / Flash):** Architecture & system design, multi-file full-stack Vue + FastAPI integration, UI/UX & interactive visuals, Gemini Live voice/multimodal flows, and broad codebase research (`research` subagent / `run_workflow` parallel fan-outs).
  - **OpenAI (Codex worker via Orca):** Surgical backend Python refactoring, SQLite WAL/OMS state-machine hardening, quantitative math/backtest verification, and adversarial code review ("second-opinion reviewer") before merging to `main`.

---

## 6. Handoffs and Context Limits

- Update `handoffs/current.md` (overwriting in place, keeping it under ~80 lines) at **each completed milestone** during long tasks—not only at session end—so progress survives sudden usage/quota limits or restarts.
- Before ending a session, follow `handoffs/create-handoff.md` to record active branch/worktree, changed files, checks run, open blockers, and the next concrete step.
- If a session grows long or hits repeated errors/rate limits, pause at a clean, verified stopping point, update `handoffs/current.md`, and recommend `/compact`, a fresh chat, or handing off to another agent (asking before spawning a new agent/worktree).
- On resume, verify `handoffs/current.md` against `git status` and recent checks before relying on it.
