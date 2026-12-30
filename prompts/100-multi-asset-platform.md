# Prompt 100: Multi-Asset Platform (Crypto, Events, Futures, Forex & Fixed Income/Commodities)

## Goal

Provide learning guides, dedicated workspaces and paper automation for additional asset classes.

## Scope agreed in chat

1. **Five new asset classes** (PAPER-only local simulation, zero real-money execution, Equities & Options untouched):
   - **Crypto (Spot):** 24/7 majors, fractional `Decimal` sizing, maker/taker fees, volatility-targeted trend & breakout/MR automation.
   - **Events (Prediction Markets):** Kalshi + Polymarket public feeds, binary YES/NO contracts ($0.01–$0.99), discovery browser, resolution rules & oracle display, probability chart, quarter-Kelly edge & catalyst automation, automatic binary settlement.
   - **Futures (CME Micro & E-Mini):** `/MES`, `/MNQ`, `/MYM`, `/M2K`, `/MGC`, `/MCL`, `/ZN`, `/6E`, `/MBT`, ~23/5 Globex calendar (`us_futures`), long & short, tick value, multiplier, initial/maintenance margin & liquidation guardrails, rollover countdown & auto-flatten, dual-direction trend & ORB automation.
   - **Forex (Spot FX):** 24/5 major/cross pairs (`24/5` calendar), pips, micro/mini/standard lots, long & short, global session clock (Tokyo/London/NY), central-bank carry differentials, trend+carry & session-range automation with macro blackout.
   - **Fixed Income & Macro / Spot Commodities:** Interactive US Treasury yield curve (`1M–30Y`, `2s10s`, `3m10y`, TIPS real yields, SOFR, HY credit spreads), bond duration ladder & spot commodities board, duration risk preview, yield-curve regime rotation & commodities macro-trend automation.
2. **Data feeds:** Zero-key public baselines everywhere (Coinbase/Kraken public, Kalshi/Polymarket public, existing Schwab/Webull, US Treasury Fiscal Data & FRED public CSV) + optional `.env` API-key upgrades (`FRED_API_KEY`, `OANDA_PRACTICE_API_KEY`, `KALSHI_API_KEY_ID`, `COINBASE_API_KEY`, `KRAKEN_API_KEY`) gracefully skipped when unset.
3. **Account isolation:** Dedicated paper accounts per asset class (`ma_accounts` in Schema v22, `account_kind` separating `local_paper` vs future `sandbox_linked`; LIVE strictly separated).
4. **Navigation & learning UX:** Compact top-nav **`Markets ▾`** dropdown (plus `NavDrawer` Markets section), collapsible `MarketPrimer` quick guides comparing each asset class to equities/options, ~40 plain-English `?` glossary explainers (`explain.js` / `ExplainButton.vue`), and unified Dashboard + Performance rollups.
