# Open ideas (not yet implemented)

Unbuilt items kept from the retired `training/` audit (reviewed 2026-12-17; full original text in `archive/training/`, which agents must not read unless the owner names it). These are ideas, not owner decisions: ask the owner before building any of them, and check the code first because this list can go stale.

## Owner-requested, not yet built (keep until implemented)
- **Spoken alerts (owner request 2026-12-18).** A voice setting that reads alerts and events aloud as notifications, the way advanced brokerage platforms do: for example fills, stop or target hits, automation start/stop/errors, price or indicator alerts, Schwab token expiry and provider outages. Open-ended; design it to fit Bullward (per-event toggles, quiet hours, volume, a short-phrase style, no secrets or account IDs spoken). The Gemini Live voice code (`backend/gemini_voice.py`, `frontend/src/geminiVoice.js`, `/api/chat/voice`) is kept, unmounted from the Chat agent, as a possible starting point; browser speech synthesis is another option. Remove this entry when the feature ships.

## Brokers and data
- Webull trade-event streaming (gRPC) to replace order polling; bracket/OCO/OTOCO and multi-leg combo orders through the Webull Trade API.
- Per-symbol/per-strategy order and buying-power accounting instead of the single `open_orders` count in `backend/venues.py` (check whether it still freezes other tickers).
- Canonical 21-char OCC symbology with per-venue adapters (today `backend/venues.py` `option_code` handles Webull only).
- Per-venue health heartbeats that pause new entries when a venue holding open risk loses data or auth.
- Optional ThetaData for historical 0DTE option bid/ask backtests (paid, owner decision).
- Multi-broker traps to design around if a second execution venue goes live: quote-vs-execution skew, FINRA $25k PDT / cash-account T+1 settled-cash tracking, cross-broker wash sales.

## Strategies
- IV-rank instrument router with 2-leg vertical spreads (bull call debit below IVR 35, bull put credit above IVR 55), atomic combo entry, +50% / 14 DTE exits, and an async AI catalyst/correlation veto.
- 0DTE options ORB+VWAP scalp using delta band, OI/volume and spread gates (the underlying ORB+VWAP and RSI+ADX signals exist in `backend/strategy_picker.py`; the option-side gating and OCO bracket do not).
- Schwab 7-day refresh-token banner exists as status only (`backend/schwab.py`); an in-UI alert at day 5.5 was not confirmed.

## Process
- Prompting checklist: one concern per prompt, state quantitative edge cases up front, never ask an LLM to recompute Python math (already echoed in `AGENTS.md`).
