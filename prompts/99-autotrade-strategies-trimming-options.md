# Prompt 99: Legacy & Active Autotrade Upgrade, Staged Winner Trimming, Expanded Strategies & Improved Options

## Goal

Improve Legacy and Active automation, expand the strategy catalog and test staged exits for winning positions. Paper results highlighted gains given back before session exits, weak follow-through on early entries and cash pressure.

## Scope agreed in chat

1. **Staged winning-position trimming** across Active Multi-Sleeve, Auto-Select, Legacy High-Risk Intraday, and Options (`exits.py`, `legacy_intraday.py`, `multi_sleeve.py`, `risk.py`, `option_strategy.py`, `paper_automation.py`), with named trim presets (`balanced_runner`, `conservative_lock`, `aggressive_runner`, `fixed_tp`), single-unit stop-ratchet floor safety, and journal visibility.
2. **Expanded strategy catalog:** Promote `donchian_breakout`, `keltner_breakout`, `volume_trend`, `bb_reversion` with validated `PARAM_FAMILIES`; add 4 new causal core signals (`supertrend`, `ema_pullback`, `nr7_breakout`, `rs_leader`) and 4 combined strategies (`SUPERTREND+ADX`, `PULLBACK+VWAP`, `KELTNER+VOLUME`, `BB_REV+RSI`) with diversified `STRATEGY_GROUPS` for Tier-2 AI selection; add 3 new Legacy Intraday playbooks (`orb_retest`, `power_hour_continuation`, `vwap_band_reversion`, 8 total) with tighter 10:00 ET confirmation; add opt-in 3rd Active Multi-Sleeve `breakout_continuation` sleeve.
3. **Improved Options strategy (`option_strategy.py`):** Multi-strategy signal input (decoupled from SMA-only), deterministic delta-band + IV-rank + liquidity/theta contract scorer, staged multi-contract trimming + breakeven stop ratchet, and opt-in local paper vertical debit spreads when IVR is elevated.
4. **Before-vs-After Causal Lab verification** and safe pause / DB backup / v22 migration / resume of existing paper runs.
