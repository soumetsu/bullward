# Current project state

Updated: 2026-12-17 (about 19:50 ET)

## Where things stand

Branch `main` at `0b4f0f6` plus **uncommitted Prompt 75 changes awaiting owner review** (do not commit without approval). `prompts/BIG.md` and `.vite/` stay untracked and untouched. Local services were restarted and verified: FastAPI Uvicorn `127.0.0.1:8001` (`INVEST_LIVE_FEED=1`) and Vite `127.0.0.1:5175`, started with `.bullward-local/start-services.sh`. Schwab refresh token valid until about 2026-12-23 14:02 ET.

## Prompt 75 (uncommitted) — fixes from testing and classroom cleanup

1. **Intermittent failures fixed:** `backend/webull.py` `_HttpPool._start` race started two event-loop threads sharing one httpx client, so about half of Webull REST calls failed ("bound to a different event loop"): Dashboard 500s, stock details 500s, empty chart candle refreshes. Regression test in `test_webull_fast.py`.
2. **Frontend links and pop-outs:** unsupported `?symbol=` shows a notice (`routes.parseRoute().symbolNotice`, shown on the chart page); pop-outs read the opener's snapshot (`readPopoutSnapshot`), survive storage quota errors, and fall back to same-tab when a pop-up is blocked; Watchlists link encoded via `chartHref`.
3. **AAPL-only removed:** default/always-on symbol is SPY (`backend/live_feed.SYMBOL`, `frontend/src/routes.DEFAULT_SYMBOL`); Technical labels follow `/api/status.symbol`. Legacy `live` account seed stays AAPL on purpose.
4. **Classroom/Yahoo cleanup:** removed yfinance requirement, Yahoo archive label/row, class reports (`report*.md`), demo checklist + `check_demo.py`, retired chart-exercise doc and screenshots; docs updated in place.
5. **Stale check scripts repaired** (`check_webull`, `check_desk`, `check_options`, plus default-symbol updates in other checks and the SmokeTest browser script).

## Latest checks (Prompt 75)

- `pytest`: 1,114 passed, 279 subtests. `node --test frontend/src/*.test.js`: 133 pass. Vite build OK.
- All `scripts/check_*.py` exit 0 except `check_gemini_live` (opt-in paid live call needing Windows `powershell.exe`; not run).
- SmokeTest: `INVEST_SMOKE_BROWSER=/usr/bin/brave PYTHONPATH=$PWD/.bullward-local/python python3 -B -m scripts.smoke_test --workstation` exit 0 (31 PASS).
- Live: 24 concurrent `/api/benchmarks` + `/api/stocks/details` all 200, 0 loop errors, one `webull-httpx` thread.

## Open items and owner decisions

- Owner review and commit approval for Prompt 75.
- `scripts/check_gemini_live.py` is Windows-only (PowerShell speech); port or retire it if still wanted.
- Wave 9 carry-overs: live market-hours paper trade exercise; restoring a previous run does not resend `params`; optional `beats_buy_hold` gate.

Older milestones (Waves 1 to 9, Prompt 74) are in `handoffs/archive.md` and `git log`.
