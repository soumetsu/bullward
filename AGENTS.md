# Project instructions for coding agents

## Work area, portability, and preservation

- Treat the active Git checkout or worktree root (`.`) as the project root. Keep project changes, local package caches, and temporary test artifacts inside it. Never hardcode machine-specific absolute paths (`C:\...` or `/home/...`), `npm.cmd`, or OS-specific shells in code, tests, or standing docs.
- Before editing, inspect the relevant files and `git status`. Preserve existing user work and follow the current prompt's scope.
- Show proposed changes and verification results to the owner for review before committing. Do not commit without approval.
- Save major prompts under `prompts/` keeping existing numbering, and record checks and observed results (including failures) in `docs/verification.md`.
- After each prompt, summarize what changed, how to observe/use it, what was verified, and what remains pending.

## User preferences and lean documentation

- Read `docs/user_preferences.md` before making product or design choices. Update it only from explicit goals, design choices, or direction changes typed directly by the owner in chat (retaining a brief chat decision record). Do not infer preferences from prompt files, external docs, or implementation defaults.
- Keep `handoffs/current.md` concise (active branch/worktree, running services, recent changes, checks, open blockers, next step) rather than letting it grow unboundedly; move older dated milestones to `handoffs/archive.md` when needed.
- Keep architecture docs (`docs/design-pipeline.md`) updated in place so stale sections do not mislead future agents.
- The old `training/` audit was reviewed and archived (see `archive/README.md`); its unbuilt items live in `docs/open-ideas.md`. Architecture invariants are in this file and `docs/design-pipeline.md`.
- **`archive/` is off limits by default.** Do not read, search, cite or act on anything in `archive/` unless the owner explicitly names it. Agents may move stale or finished material there with `git mv` (keep its relative path, e.g. `archive/<old-folder>/...`) and add an index row to `archive/README.md`; never delete it unless the owner asks. A root `.ignore` keeps ripgrep-based search out of it.

## Credentials and external venues

- Keep API keys, secrets, OAuth tokens, passwords, and account IDs out of source code, prompts, logs, docs, and Git. Use environment variables or the git-ignored `.env` / `backend/data/*.json` token files.
- **Webull & Charles Schwab:** Treat production brokerage execution as opt-in behind explicit venue flags, risk limits, and kill-switches. Default new execution work to local paper simulation or sandbox.
- For **Charles Schwab OAuth 2.0**, use `https://127.0.0.1:8182` (and `https://127.0.0.1` fallback) as callback URLs; never commit `schwab-token.json` or `.env`.

## Dependencies and environment procedure

1. Inspect the OS, Python interpreter, Node.js, package managers, and dependency manifests/lockfiles. Reuse the local checkout environment (`.bullward-local/` or `.venv`) and `frontend/package-lock.json`; do not recreate environments unnecessarily.
2. Declare all direct Python imports in `backend/requirements.txt` (do not rely on transitive dependencies of unused packages). Prefer pooled async/quant libraries (`httpx`, `websockets`, `exchange-calendars`, `numpy`, `pytest`) over unpooled stdlib `urllib`/`HTTPSConnection` clients or hardcoded single-year calendars.
3. For any missing dependency, explain its purpose, compatible version, exact install command, target, and affected files, and obtain owner approval before installing or modifying manifests/lockfiles.
4. Run a version/import/build check after setup and record it in `docs/verification.md`.

## Core engineering & trading architecture invariants

1. **Server-Side Execution Engine:** Never run automated trading loops inside a browser tab (`AutomationDesk.vue` promise queues or `requestAnimationFrame` screenshot loops). Automated strategy evaluation, sizing, and stop/bracket management must run in a persistent backend Python async engine; the browser is a stateless observer/control surface.
2. **Two-Tier Fast/Slow Intelligence (Zero LLMs in the Hot Path):**
   - **Tier 1 (Fast Deterministic Loop, `<50 ms`):** Market data ingestion, indicator ring buffers, NBBO liquidity/spread gates, risk/ATR sizing, order routing, and intrabar OCO/trailing/time exits run in pure Python with zero LLM calls and zero PNG captures.
   - **Tier 2 (Async AI Supervisor, Out-of-Band):** OpenAI/Gemini agents run asynchronously (regime classification, macro/earnings catalysts, multi-leg structure advice, post-trade audits) and write structured state read by Tier 1.
3. **Database & Concurrency (`backend/database.py`):** Keep all SQLite DDL in centralized startup migrations with `WAL` mode and `busy_timeout`. Never run `CREATE TABLE`/`ALTER TABLE` or O(N) full-history scans inside live request/WebSocket handlers or `BEGIN IMMEDIATE` write locks. Use `httpx.AsyncClient` connection pooling and never hold locks across network awaits.
4. **Market Microstructure, Risk & Backtesting:**
   - Preserve Level 1 quotes (`bid`, `ask`, `bid_size`, `ask_size`, `last`, `quote_time_ms`, `recv_ts_ms`).
   - Enforce strict quote-age and spot-vs-option timestamp sync gates (never route orders on 15-minute delayed sandbox quotes against real-time spot).
   - Enforce spread, Volume, and Open Interest gates before entry. Size by dollar risk and stop distance (`floor((Equity * RiskPct) / ((StopDist + Slippage) * Multiplier))`), not fixed share counts. Attach explicit hard stops, profit/trailing rules, and time cutoffs (mandatory `15:30–15:45 ET` flatten for 0DTE).
   - Backtests must charge realistic spread crossing, slippage, and fees, evaluate intrabar `High`/`Low` stops, and report Net P&L, Cost Drag %, Max Drawdown, Profit Factor, Expectancy ($R$), and Sharpe/Sortino.

## Verification, SmokeTest, and AutoLoop

- **Local services:** start and stop the workstation from the project root with `python -m scripts.services start|status|restart|stop` (backend `127.0.0.1:8001`, Vite `127.0.0.1:5175`; servers run in their own session and survive the agent that started them). Never background raw `uvicorn`/`vite` inside an agent shell, and never start a second copy when `status` reports them healthy.
- **SmokeTest** is a repeatable, no-edit check (`python -m scripts.smoke_test --workstation`) that starts isolated local services, drives the real UI in a browser, and verifies rendered output against SQLite.
- **AutoLoop:** On a failed check, diagnose root cause, apply the smallest in-scope fix, and rerun—stopping on pass, after 5 cycles, or when owner approval is required. Record results in `docs/verification.md`.

## Multi-model collaboration in Orca IDE

- **One Writer Per Worktree:** Never let two edit-capable agents modify the same working tree simultaneously. Use Orca child worktrees (`--worktree new-child`) for parallel writes and shard by clean module boundaries (`backend/` vs `frontend/`).
- **Cross-Model Review:** Use Antigravity (Gemini) and OpenAI (Codex) together—e.g., one implements while the other performs a read-only adversarial review before merging to `main`.

## Handoffs and Context Limits

- Update `handoffs/current.md` (overwriting in place, keeping it under ~80 lines) at **each completed milestone** during long tasks—not only at session end—so progress survives sudden usage/quota limits or restarts.
- Before ending a session, follow `handoffs/create-handoff.md` to record active branch/worktree, changed files, checks run, open blockers, and the next concrete step.
- If a session grows long or hits repeated errors/rate limits, pause at a clean, verified stopping point, update `handoffs/current.md`, and recommend `/compact`, a fresh chat, or handing off to another agent (asking before spawning a new agent/worktree).
- On resume, verify `handoffs/current.md` against `git status` and recent checks before relying on it.
