# Prompt 98: Causal Historical Automation Testing Lab (AI & Non-AI)

## Goal

Test single-session and multi-session automation across multiple symbols with strictly historical inputs, bounded parallelism and optional AI comparison.

## Scope agreed in chat

1. **Strictly causal simulation engine (`backend/sim_lab.py`)** over cached Schwab historical bars (`1m`, `5m`, `15m`, `30m`, `1d`) and archived news/earnings with physical slice barriers (`CausalSlice(as_of)`), verified by an automated anti-lookahead canary test.
2. **Run granularities:** Single-Day Batch (`1 market day per run`), Multi-Day Window (`N market days per run`), and Rolling Walk-Forward across single or multi-stock baskets, supporting Active Multi-Sleeve, Legacy High-Risk Intraday, Auto-Select, Individual/Combined Strategies, Options Simulation (modeled chain), and Paired A/B comparisons.
3. **AI & Non-AI modes (`backend/sim_lab_ai.py`):**
   - Parallel multi-process Non-AI execution (`ProcessPoolExecutor`, configurable 1–12 workers for a 16-core / 32 GB workstation).
   - Causal AI-in-the-loop mode routed through `backend/ai_router.py` (DeepSeek fast triage + OpenAI trade review) with **Blind-Date & Ticker Masking** ON by default to prevent LLM historical-memory leakage, counterfactual veto tracking (AI Lift & Veto Accuracy %), per-experiment USD spend cap (default `$1.00`), and SQLite prompt-result caching (`sim_ai_cache`).
4. **Durable persistence & UI (`sim_experiments`, `sim_runs`, `sim_trades` in Schema v22; `AutomationLab.vue`, `/?source=lab`):**
   - Per-run matrix showing Net P&L ($/%), SPY return & alpha, Win Rate, Profit Factor, Expectancy (R), Sharpe, Sortino, Max Drawdown, Cost Drag %, MFE/MAE, trimmed gains, and AI veto lift, plus drill-down `BullChart` equity curves, trade/trim ledger, and candle replay.
