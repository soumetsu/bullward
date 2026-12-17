# Current project state

Updated: 2026-12-16 (evening)

## STOPPING POINT 2026-12-16 evening: Wave 8 complete, UNCOMMITTED (owner will merge and commit after usage resets)

Branch main at `ac0d721` (Wave 7); Waves 6 and 7 are committed, nothing is pushed. The working tree holds all of Wave 8 plus the engine-defect fixes, tested and green (see "Wave 8" in `docs/verification.md`): analyzer (backend, page, review fixes), replay/soak harness, wide SmokeTest checks, engine fixes in `paper_automation.py`, `paper.py` (bounded `_live_candles`), `main.py` (local-origin guard). No workers are running (all stopped). `prompts/BIG.md` untouched. Servers: backend on 8001 and Vite on 5175 are mine, running current code (Schwab-first, Wave 8). Schwab refresh token expires about 2026-12-23.
Next steps: (1) review and commit Wave 8 (one commit; AGENTS.md wants owner approval); (2) decisions: per-symbol cost calibration for the backtest, longer daily history for swing, run-settings column for signal parameters (schema v8), live rsi/macd parity, Webull-routed SELL claim; (3) run a recommendations refresh from the app (cache only) so the UI shows the sweep results; (4) Wave 9: live engine on real Schwab data at market open (paper only), then final adversarial review. Workers available again: Claude resets about 10:40 PM ET, Codex about 11:02 PM ET; Fable needs paid credits.

## Wave 7 (committed `ac0d721`, not pushed)

Exit profiles per horizon, execution delay, 35% tax, scorecards with the pass bar, walk-forward sweeps, recommender API (schema v6 and v7), horizon picker and red failing banner in the UI, review fixes. Open items under Wave 7 in `docs/verification.md`.

## Wave 6 (committed `daf3bcc`, not pushed)

History data (Schwab + Massive, cached, cross-checked), Schwab-first quotes and options with Webull fallback, local Schwab order preview (no sends), pytest and coverage tooling, 11 review fixes.

## Schwab connected and compared (2026-12-16)

Wave 5 committed (`5e85108`), follow-up uncommitted until approved: Schwab loopback login listener (`schwab_callback.py`), expiry reminder in Welcome back, comparison results in `docs/verification.md`. Schwab is authorized (refresh expires 2026-12-23; weekly re-login, about 20 s via Technical). Schwab stream and option chains are real-time; Webull options are 15-minute sandbox; Webull MQTT stream still times out. Servers: backend/frontend run from `main` (backend on 8001 restarted on the listener code). Open: Webull option-data subscription and API access; Schwab size units; make Schwab the default option source; `websockets` requirement approval; follow-ups on `recv_ts_ms` stamping and observation labels.

Older milestones (Waves 1 to 5, Welcome back, prompts 66 to 73 and earlier) are in `handoffs/archive.md`.
