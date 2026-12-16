# Bullward · Complete Issues, Solutions & Multi-Horizon Trading Reference

This document preserves the full architectural, backend, brokerage API, prompting/setup, backtesting, and algorithmic audit of **Bullward (Prompts 01–65)** so future human and AI contributors can upgrade the codebase systematically on `main`.

> **Status Note (Sync with `main` @ `28b72fe`, Prompts 70–72):** `main` has already resolved items **1.1** (`exchange_calendars` in `backend/timeframes.py`), **1.3 / 1.5** (`PRAGMA journal_mode=WAL`, `busy_timeout=5000`, and centralized schema v1 in `backend/database.py`), **1.4** (`PRAGMA data_version` in `backend/main.py`), and frontend `routes.js` / `EngineStatus.vue`. Focus next on **1.2** (server-side `TradingEngine`), **1.6** (`httpx.AsyncClient` pooling & `venues.lock`), **2.1–2.3** (Webull MQTT/gRPC + Charles Schwab API), **3.1–3.2** (algorithm & `backtest.py` overhaul), and **4** (3-horizon execution).

### Interactive HTML Visuals in `training/visuals/`
1. [`01-architecture-current-vs-target.html`](./visuals/01-architecture-current-vs-target.html) — Current Browser-Driven Serial Loop vs. Target Two-Tier Fast/Slow Server Engine.
2. [`02-aapl-backtest-microstructure-reality.html`](./visuals/02-aapl-backtest-microstructure-reality.html) — Interactive AAPL 42-Fill Backtest Friction & Slippage Simulator.
3. [`03-broker-and-market-data-matrix.html`](./visuals/03-broker-and-market-data-matrix.html) — Filterable Comparison of Webull OpenAPI, Charles Schwab API, Tradier, Tastytrade, IBKR, ThetaData, and Polygon.
4. [`04-three-horizon-strategy-explorer.html`](./visuals/04-three-horizon-strategy-explorer.html) — Interactive 3-Horizon Trade Lifecycle Explorer (0DTE SPY Scalp, Intraday NVDA Momentum, Multi-Day MSFT Vertical Spread).

---

## 1. Backend Architecture, Concurrency & Database Issues + Fixes

| # | Issue & Exact Code Location | Why It Breaks / Degrades Performance | Concrete Engineering Fix |
|---|---|---|---|
| **1.1** | **Hardcoded `2026` Exchange Calendar Cliff** (`backend/timeframes.py:13-28`, `backend/overview.py:12-17`) | `if day.year != 2026 or day.weekday() >= 5: return None`. Starting **2027-01-01**, 100% of live/replay candles, VWAP, snapshots, backtests, and automated runs return empty or raise `ValueError`. | Replace hardcoded `HOLIDAYS_2026` with `exchange_calendars` (`XNAS`/`XNYS`) supporting multi-year holidays, early closes, and extended session bounds. |
| **1.2** | **Browser Tab Owns the Trading Loop & `rAF` Freeze** (`frontend/src/components/AutomationDesk.vue:75-187`, `FrozenChartCapture.vue:8-23`) | Opens up to 30 browser WebSockets, chains all tickers onto **one serial JS Promise queue** (`queue = queue.then(...)`), awaits `2 requestAnimationFrame` ticks to render PNGs (which browsers throttle/freeze when the tab is hidden!), and kills trading on `pagehide` (`POST /stop`). | Move strategy execution, candle tracking, sizing, and order/stop routing into a server-side Python `TradingEngine` daemon. Make `AutomationDesk.vue` a stateless observer over 1 multiplexed WebSocket. |
| **1.3** | **Global Write Lock Held During 1s Full-History O(N) Scans** (`backend/main.py:94-100`, `backend/paper.py:521-548`, `backend/candles.py:48-113`) | `watch_paper_account` runs every 1s, opens `BEGIN IMMEDIATE`, and scans + `json.loads()`-decodes **every observation since genesis** (225k+ rows) for each held symbol. No `WAL` mode or `busy_timeout` is configured anywhere. | Enable `PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000;`. Maintain incremental in-memory bar aggregators + watermarks (`WHERE id > last_processed_id`) so 1s checks are O(1). |
| **1.4** | **30-Socket `st_mtime_ns` Thundering Herd & WAL Incompatibility** (`backend/main.py:615-625`) | `live_candles` checks `feed.db_path.stat().st_mtime_ns` every 1s. Any write for 1 ticker wakes all 30 sockets to rebuild full history; under WAL mode, `-wal` writes don't update `.sqlite3` `mtime_ns` until checkpoint, stalling charts. | Broadcast bar/quote deltas directly from an in-memory `asyncio` pub/sub event bus per `(symbol, interval)` instead of polling filesystem `mtime_ns`. |
| **1.5** | **Ad-Hoc DDL Inside Live Requests & Orphaned Rows** (`paper.py:71-88`, `venues.py:35-47`, `paper_automation.py:143-149`, `workspace.py:283-318`) | 11 modules run `CREATE TABLE IF NOT EXISTS` / `ALTER TABLE` during live calls, invalidating SQLite statement caches. `delete_portfolio()` (`workspace.py:297`) forgets `mixed_runs`, `option_runs`, `decisions`, `decision_snapshots`, and `decision_captures`. | Move all schema DDL into one versioned startup migration (`backend/migrations.py`) with proper `ON DELETE CASCADE` foreign keys. |
| **1.6** | **Unpooled Blocking HTTPS, Global `venues.lock` & Nested `asyncio.run()`** (`webull.py:93`, `decisions.py:410`, `venues.py:13`, `paper_automation.py:377`) | Every Webull/OpenAI call creates a fresh TCP+TLS connection; `venues.lock` blocks orders/liquidation during 30s background syncs; `asyncio.run(screen(...))` spins up a nested loop inside a sync FastAPI thread. | Share a persistent `httpx.AsyncClient` connection pool on `app.state`; make routes `async def` end-to-end; scope locks per `(book, symbol)` and never hold locks across network awaits. |
| **1.7** | **Secondary Ledger Quirks** (`backend/paper.py:114-119, 300-316`) | `watched_symbols()` omits primary `paper_accounts.shares > 0` (relying on hardcoded `AAPL`), and `_pnl()` misses unrealized P&L on secondary symbols that have no prior `paper_pnl` row. | Unify all equity & option positions into one normalized `positions(book, symbol, instrument, qty, cost_basis)` table; drop legacy single-symbol columns on `paper_accounts`. |

---

## 2. Webull OpenAPI, Charles Schwab API & Multi-Broker Architecture

### 2.1 Squeezing Full Value Out of Paid Webull Developer Services
1. **Use Batch Endpoints + Webull MQTT & gRPC Streaming:**
   - Currently `webull.py:120-130` queries **1 symbol per HTTP connection**, firing 480–1,920 requests/min across 30 tickers and hitting Webull's ~600 req/min / 1 req/s rate limits (`HTTP 429`).
   - **Upgrade:** Batch all watched tickers into single `symbols=SPY,QQQ,NVDA,...` REST calls, subscribe to Webull's official **MQTT over TLS (`wss://data-api.webull.com:8883/mqtt`)** Protobuf `TICK`/`SNAPSHOT`/`QUOTE` streams for real-time sub-second market data, and connect **Webull gRPC trade events** to replace 30-second order polling (`venues.py:204-210`).
2. **Stop Discarding `bid`, `ask`, and Quote Sizes (`backend/webull.py:75-80`):**
   - Retain `bid`, `ask`, `bid_size`, `ask_size`, `last_size`, and `pre_close` in `normalize_snapshot()`.
3. **Fix the Live-Spot vs. 15-Minute-Delayed Sandbox Options Desync (`backend/option_chain.py:54-98`):**
   - Production `US_OPTION` returned `403` because mobile/desktop Webull quotes use Display licenses, whereas OpenAPI requires the **OPRA Non-Display / OpenAPI Options** permission enabled on the API key.
   - Remove the silent `except WebullError:` fallback (`option_chain.py:57-59`) and the `180 + 60 * delay` **18-minute staleness loophole** (`option_chain.py:97`) for automated execution—never price or execute options off 15-minute delayed quotes paired with real-time underlying spot!
4. **Remove the Global Single-Order Lock & Add Brackets/Spreads (`backend/venues.py:213-291`):**
   - Replace `if data["open_orders"]: raise ValueError(...)` (`venues.py:286`) with per-symbol/per-strategy position & buying-power accounting so a resting order on `AAPL` does not freeze the other 29 tickers.
   - Add Webull Trade API support for `STOP`, `STOP_LIMIT`, `EXT` extended hours, server-side `MASTER` / `OTO` / `OCO` / `OTOCO` brackets, and multi-leg `NORMAL` option combo orders.

### 2.2 Adding Charles Schwab Trader API & Optional Historical OPRA Data
- **Charles Schwab Trader API ($0/mo with retail account):** Provides free **real-time OPRA option chains + live Greeks ($\Delta, \Gamma, \Theta, \text{Vega}, \text{IV}$)** over WebSockets plus native **1-to-4 leg option spreads and `1st-Triggers-OCO` bracket orders**. Build a small UI/CLI banner tracking Schwab's **7-day OAuth refresh-token expiry** (alerting at Day 5.5 for a 15-second re-auth) and remember Schwab has no API sandbox (route paper tests through your upgraded local NBBO simulator).
- **ThetaData ($40–$80/mo, optional):** Neither Webull nor Schwab provides historical 1-second/1-minute OPRA option bid/ask chains for expired 0DTE contracts. Add ThetaData when you want high-fidelity historical 0DTE/options backtesting.

### 2.3 Five Traps to Guard Against When Using Multiple Brokers / Feeds Together
1. **Quote-vs-Execution Skew & Adverse Selection:** Reading signals from Feed A (Schwab WS) and routing to Broker B (Webull REST) adds 50–300 ms skew—missing fast winners and filling reversals. *Rule:* Check the execution venue's stream or cap marketable limits tightly (`Mid + max_slippage`).
2. **Fragmented Capital, FINRA $25k PDT & T+1 Cash Settlement:** Splitting $30k into $15k + $15k puts *both* margin accounts under the $25k PDT limit (3 day trades / 5 business days). For <$25k active 0DTE/scalping, a **Cash Account** avoids PDT (options & equities settle **T+1** next morning), provided your OMS tracks `settled_cash_remaining` intraday to prevent Good-Faith Violations (GFVs). Also note positions cannot cross-margin across two brokers.
3. **Cross-Broker Wash Sales:** Taking a loss on `NVDA` at Broker A and buying `NVDA` (or an `NVDA` option) within 30 days at Broker B triggers an untracked IRS wash sale. *Rule:* Partition disjoint ticker universes or strategy horizons per broker (e.g., Equities on Webull, Options/Spreads on Schwab).
4. **OCC Symbology & Formatting Mismatches:** Normalize all options internally to canonical **21-char OCC format** (`ROOT[6] + YYMMDD + C/P + STRIKE*1000[8]`) with per-venue adapters, and normalize equity class separators (`BRK.B` vs `BRK-B`).
5. **Partial-Outage Blast Radius:** Implement independent venue health heartbeats; if data or execution auth drops on a venue holding open intraday risk, trigger an immediate alert and pause new entries.

---

## 3. Automated Trading Algorithm Audit & AAPL Backtest Teardown

### 3.1 Defects in Current Strategies
- **`SMA(2, 3)` on 1m Bars (`paper_automation.py:61-63`):** $\text{SMA}_2 - \text{SMA}_3 = (C_t + C_{t-1} - 2C_{t-2})/6$ trades single-bar noise and bid-ask bounce (42 fills in 119 minutes).
- **`RSI(14)` Infinite Bag-Hold (`indicators.py:221-237`):** Buys crossing above `30` and *only* sells crossing below `70`. If price dumps and RSI stays `< 70`, it never exits and has no stop-loss.
- **`OpenAI + SMA` Hard-Lock & Redundant `scanner.py` (`decisions.py:497-500`, `scanner.py:18-42`):** `scanner.py` pays `gpt-4.1-mini` up to 15s just to copy `sma["crossover"]` JSON Python already computed. `_validate()` locks OpenAI strictly to SMA crossovers, and 2 sequential vision calls × 30 serial tickers takes 2–7.5 minutes—exceeding `MAX_DECISION_AGE = 5m` (`paper.py:15`).
- **Price-Blind Share Sizing (`risk.py:22-30`):** Fixed `1` unit (`conservative`/`balanced`) or `3` units (`aggressive`) ignores share price, ATR volatility, stop distance, and account equity.
- **Options Strategy Flaws (`option_strategy.py:43-65`):** Hardcodes `expiry > today()` (banning 0DTE), ignores spread %, Volume, OI, and Greeks, suffers a `.quantize(Decimal(".01"))` banker's rounding rejection bug at line 62 (`price > limit` in `venues.py:259`), and has **zero intrabar stop-loss, take-profit, trailing stop, or 15:30 ET 0DTE flatten**.

### 3.2 Five Fatal Flaws in `backtest.py` & the 119-Minute AAPL Audit
1. **Zero-Friction Illusion:** Reported `-$0.1724` P&L across 42 fills assumes `0` spread, `0` slippage, and `0` fees. On a $10k (40-share) AAPL position with `$0.015` half-spread + `$0.010` slippage + `$0.02` fee, 42 fills lose **-$42.84 in friction in 2 hours** (-$49.74 net; >$40k/yr annualized bleed). On 1 ATM 0DTE option contract, 42 fills lose **~$212 in 2 hours**.
2. **Receipt-Clock Drop Bug (`backtest.py:55`):** `clock <= minute + MINUTE` discards any `:59.8` trade arriving over the network 1 ms+ after `:00.0`—dropping **294 ticks (3.6% of all ticks)** right at candle closes and flipping SMA(2,3) signals (`+$0.0956` vs `-$0.1724` on the same recording).
3. **1-Share Denominator Distortion (`backtest.py:38, 71`):** Leaves ~65–75% of `$1,000` cash idle while dividing 1-share P&L by `$1,000`.
4. **Close-Only Last-Trade Execution:** Never crosses `bid`/`ask` and never tests intrabar `High`/`Low` against stops/targets.
5. **No Statistical Validity or Quant Metrics:** 119 minutes of 1 stock on 1 morning with zero out-of-sample walk-forward testing and no Sharpe, Sortino, Profit Factor, Max Drawdown, Expectancy ($R$), or Cost Drag reporting.

---

## 4. Three Reference Multi-Horizon Algorithms (Target Engine Specs)

### Horizon 1: 0DTE Options ORB + VWAP Momentum Scalp (`SPY` / `QQQ` / `NVDA`)
- **Pre-Condition (Async AI Tier, 09:45 ET):** `RegimeState.allow_0dte == True` (no imminent CPI/FOMC shock; VIX/breadth supportive).
- **Deterministic Signal (`<50 ms` Fast Loop):** Underlying breaks `15m Opening Range High (09:30–09:45)` while `Price > Session_VWAP`, `EMA(9,1m) > EMA(21,1m)`, `RVOL_1m >= 1.8x`, and time `< 13:45 ET`.
- **Contract & Liquidity Gate:** `expiry == today()`, `|t_opt - t_spot| <= 1.0s` (0 delay), `0.38 <= |delta| <= 0.48`, `(ask - bid)/mid <= 2.5%`, `OI >= 2,500`, `Volume >= 1,000`.
- **Sizing & OCO Exits:** Cash account `1.0–1.5%` equity risk divided by `(0.25 * Premium + Slippage) * 100`. Mid-pegged limit entry (`800 ms` step `+0.01`). Immediate OCO bracket: `-25%` premium hard stop (or underlying break back inside ORB), scale `2/3` at `+30%` moving stop to breakeven, trail `1/3` on 1m `EMA(9)`, `12-min` stall theta exit (`< +8%`), and mandatory **`15:30 ET` hard flatten**.

### Horizon 2: Intraday Equity Momentum (`15m/5m/1m` VWAP + ADX + ATR Engine)
- **Multi-Timeframe Filter:** `15m Close > EMA(9) > EMA(21)` + `5m Wilder ADX(14) > 22` (blocks sideways chop!) + `1m` low-volume pullback to `Session_VWAP` followed by `>= 2.0x RVOL` reclaim candle close.
- **Liquidity Gate:** `(Ask - Bid) / ATR(14, 5m) <= 0.10` and `Spread_bps <= 5 bps`.
- **ATR Volatility Sizing & Exits:** `Stop = Entry - 1.5 * ATR(14, 5m)`; `Shares = floor((Equity * 0.005) / (Stop_Dist + Slippage))`. Marketable limit entry (`Ask + $0.02` cap); sell `50%` at `+1.5R` moving stop to breakeven; trail remaining `50%` via 5m Chandelier stop (`Highest_High - 2.0 * ATR_5m`); flatten `15:55 ET`.

### Horizon 3: Multi-Day Swing & IV-Rank Vertical Options Spread (`1h` / `Daily` Watchlist)
- **Batch Watchlist Scan (15:45 ET):** `Daily Close > SMA(50) > SMA(200)`, pullback within `0.5 * ATR_1d` of rising `EMA(21, 1d)`, and `1h` MACD + `RSI(14)` (`40–50` hook up) resumption.
- **IV-Rank Instrument Router:**
  - `IVR < 35%` -> **Bull Call Debit Vertical** (`Buy ~0.50 Δ ATM / Sell ~0.25 Δ at +2 ATR target`, 30–45 DTE; cuts net theta bleed by ~70%+).
  - `IVR > 55%` -> **Bull Put Credit Vertical** (`Sell ~0.30 Δ / Buy ~0.15 Δ`, 30–45 DTE).
- **Async AI Catalyst & Correlation Check (1 LLM call per candidate):** Veto if earnings `< DTE` or if GICS sector count `> 2` / portfolio beta-weighted delta exceeds budget.
- **Atomic Execution & Multi-Day Management:** Submit 2-leg combo net-limit at mid (step `$0.02` every 15s; never leg in separately). Persist across restarts in SQLite; auto-close at **`+50%` max profit**, `-45%` debit / daily `SMA(50)` breakdown stop, or **`14 DTE` roll/exit**.

---

## 5. Prompting & Project Setup Best Practices Checklist

1. **One Concern Per Prompt:** Keep database/backend architecture prompts separate from UI styling tweaks and Git release steps. Run a dedicated cleanup/refactor pass every ~8–10 features.
2. **Specify Quantitative Invariants Up Front:** State exact edge cases in trading prompts (what happens on tied averages, wide spreads, stale quotes, partial fills, market close, and restart recovery).
3. **Never Ask an LLM to Re-Compute Python Math:** Use deterministic Python for indicators, crossovers, spreads, sizing, and stops; reserve LLM calls for asynchronous regime, news/catalyst, and trade-structure reasoning.
4. **Overwrite State Files Instead of Appending Forever:** Keep `handoffs/current.md` under 80 lines of *active* state so agents don't burn 20k tokens reading obsolete historical notes on every turn.
