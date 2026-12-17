# Current project state

Updated: 2026-12-17 (about 11:15 ET)

## Where things stand

Branch `main` at `3ada8c0` (Wave 9, committed and pushed to `origin/main` on 2026-12-17 with owner approval). `prompts/BIG.md` stays untracked. `prompts/BIG.md` is untracked and untouched. No Orca workers are active except idle finished ones (calib-history, live-verify, live-params can be reopened with `send`). Servers (mine): backend 8001 and Vite 5175 run the final Wave 9 code; schema is v8. Schwab is authorized; the refresh token expires 2026-12-23 ~14:02 ET (weekly re-login at `/api/schwab/login`).

## Uncommitted UI feedback (2026-12-17, awaiting owner review)

Header gear Settings menu now holds Replay, Backtest and Chat & voice; the automation setup panel is two columns on wide landscape screens; the tickers box (`TickerTextarea.vue`) autocompletes from `/api/stocks/search` (Tab or Enter accepts). Node 121 pass, Vite build OK, headless browser check passed; SmokeTest not rerun.

## Uncommitted: left menu, ticker tape, pop-outs (2026-12-17, awaiting owner review)

Left hamburger drawer replaces the gear menu (`NavDrawer.vue`); scrolling ticker tape under the header (`TickerTape.vue`, `GET /api/stocks/tape`, Schwab batch then Webull); pop-out windows for the order ticket (`?source=live&panel=order`) and the automation setup, decisions and positions (`?source=automation&panel=...`); Webull Open P&L percentage computed locally. Node 126 pass, build OK, tape tests 5 pass, SmokeTest exit 0. Backend restarted for the new endpoint.

## Uncommitted: Analyzer long-term horizon (2026-12-17, awaiting owner review)

Analyzer Long-term horizon with its own gate, thesis-stop sizing, multi-year facts and 7-day news window; swing uses a wider spread cap (`risk.SWING_STOCK_LIMITS`, also in the live engine) and does not wait on old quotes. Full gate 1,106 passed, SmokeTest exit 0. Details in `docs/verification.md`.

## Open-market live check (done 2026-12-17, paper only)

`scripts.live_verify` (SPY, QQQ, 1m, 60 min from 09:31 ET) ended **pass_with_notes**: Schwab stream 3,513 quotes per symbol, no gaps, 0 reconnects, live bars matched history, 0 invariant failures, 0 order attempts. The 9/21 EMA rule produced no crossover, so 0 orders: entry, fill and exit are still proven only by the replay soak. One warning: 2 REST comparison calls failed with `SchwabError` (undiagnosed). Measured p75 half-spreads (bp): SPY 0.14, QQQ 0.28, AAPL 0.61, MSFT 1.49, NVDA 0.75, TSLA 1.46; MSFT is wider than the default table (0.6). Details in `docs/verification.md`. Backend is back up on 8001 (health ok); Vite on 5175.

## Wave 9 content (details and counts in `docs/verification.md`)

Per-symbol cost profiles (`backend/costs.py`); Schwab-only price history (Massive is news only), 10-year swing window, `rsi_reversion` family; buy-and-hold benchmark on every scorecard; schema v8 `params_json`, `signal_params.py`, live/backtest parity proven for every sweep variant; stock entry quote-age and spread gate (`risk.STOCK_LIMITS`); Webull SELL claim fix; delayed-quote gate fix; live verification tool (`scripts/live_verify.py`); manual trading window restyled as a brokerage terminal with a Schwab Level 1 quote strip. Independent review found 17 issues, all fixed.

## Checks on the final tree

pytest 1081 passed with all coverage floors PASS (backend total 79.6%); unittest 818 OK; node 121 pass; vite build OK; SmokeTest `--workstation` exit 0 (21 browser, 7 chart, 3 SQLite PASS); replay soak 216 runs, 0 invariant failures.

## Sweep results (real Schwab history, cached in the app database)

Scalp 0 of 96 and intraday 0 of 96 pass; swing 22 of 36 pass the owner's bar, 5 significant after the haircut (AAPL rsi, ema_cross, macd; MSFT ema_cross; TSLA rsi). All passing swing rules trail buy-and-hold in absolute return (AAPL +22.6% vs +712%) with 2 to 5% drawdowns against 34 to 74%.

## Open items and owner decisions

- A second open run that actually trades (looser rule or more symbols) to exercise live entry, fill and exit; diagnose the 2 REST comparison failures.
- Optional `beats_buy_hold` pass gate; swing risk per trade (now 1%); the swing "passes" are a bull-market, survivorship-flattered result.
- Old worker worktrees in `/home/henry/orca/workspaces/bullward/` (about 25) hold unmerged diffs and were not removed; `backend/data/market-observations.sqlite3` is 1.7 GB.
- Known: restoring a previous run in the desk does not resend its params; thin stocks are blocked unless the quote is under 5 s old; Webull MQTT no-CONNACK and the OPRA subscription remain open; `decisions.ask_openai` still uses `urllib`.

Older milestones (Waves 1 to 8) are in `handoffs/archive.md`.
