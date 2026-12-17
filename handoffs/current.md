# Current project state

Updated: 2026-12-17 (about 16:10 ET)

## Where things stand

Branch `main` committed and pushed to `origin/main` on 2026-12-17 with owner approval. `prompts/BIG.md` stays untracked and untouched. Live local services were restarted and verified healthy: FastAPI Uvicorn on `127.0.0.1:8001` (`INVEST_LIVE_FEED=1`, `/api/health` ok, 0 active automation runs, 0 pending local orders) and Vite on `127.0.0.1:5175` (`/api/health` proxy ok). Schwab is authorized (refresh token valid until ~2026-12-23 14:02 ET).

## Recently landed (2026-12-17)

1. **Prompt 74 — Editable dashboard Markets, Daily portfolio label, and Webull strategies:**
   - `Overview.vue` & `dashboardMarkets.js`: Replaced failing FRED CSV / crypto benchmark fetches with `GET /api/stocks/tape` (Schwab batch quotes with Webull fallback; defaults `SPY`, `QQQ`, `DIA`, `USO`, `IBIT`) and added an **Edit** panel (`localStorage` up to 12 stock or paper-portfolio cards, including built-in `portfolio:live`).
   - `Overview.vue`: Dashboard Paper portfolios cards consistently use the `Daily` label instead of `Since import`.
   - `backend/paper_automation.py`, `backend/indicators.py`, `backend/signal_params.py`, `backend/decisions.py`, `frontend/src/automationOptions.js`, `AutomationDesk.vue`: Unlocked all stock strategies for Webull PaperTrade (commits SQLite state before `option_strategy.route(...)`, records evaluated Level 1 quote gates, and attaches/releases pre-claimed Webull `SELL` exits cleanly; options remain OpenAI-reviewed). Exposed specialized single signals (`rsi_reversion`, `adx`, `orb`, `vwap`) in the Strategy dropdown and added regime-filtered trend confluence `EMA+MACD+ADX`.
2. **Webull option leg sync, Analyzer autocomplete, and blotter pop-out:**
   - `backend/venues.py` & `backend/tests/test_venue_option_code.py`: `option_code()` reconstructs single-leg OCC option codes when Webull omits `option_symbol`.
   - `SymbolSuggestInput.vue` & `Analyzer.vue`: Company/ticker autocomplete on Analyzer stock input.
   - `routes.js`, `AutomationDesk.vue`, `PaperPortfolios.vue`: `blotter` pop-out panel (`?source=automation&panel=blotter`).

## Latest checks

- Frontend: `node --test frontend/src/*.test.js` 131 pass; Vite production build OK (110 modules).
- Backend targeted suites: `pytest` 136 passed (`test_live_params.py` 22 passed, `test_signals.py`, `test_signal_param_parity.py`, `test_review_fixes_w7_live.py`, `test_wave2_automation.py`, `test_decisions_prompt.py`, `test_strategy_picker.py`, `test_backtest_engine.py`); `test_venue_option_code.py` + `test_webull_fast.py` 14 passed.
- Browser & SQLite SmokeTest: `INVEST_SMOKE_BROWSER=/usr/bin/brave PYTHONPATH=.bullward-local/python python3 -B -m scripts.smoke_test --workstation` exit 0 (21 Browser PASS, 7 Chart PASS, 3 SQLite PASS).
- Live proxy checks (`http://127.0.0.1:5175`): `/api/health` returns `{"status":"ok"}`; `/api/stocks/tape?symbols=SPY,QQQ,DIA,USO,IBIT` returns 5 live Schwab quotes; `/api/automation/options` returns 14 strategies. `git diff --check` clean.

## Open items and owner decisions

- Open from Wave 9: a live market-hours paper trade exercise (the 60-min 9/21 EMA open check had 0 crossovers and 2 transient Schwab REST comparison errors); restoring a previous run in the desk does not resend `params`; optional `beats_buy_hold` pass gate.

Older milestones (Waves 1 to 8) are in `handoffs/archive.md`.
