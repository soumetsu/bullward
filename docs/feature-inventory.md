# Bullward feature inventory

| Area | Current features |
| --- | --- |
| Profiles | A Default profile is active on first load. Create and switch local profiles, select a generic avatar, edit the display name and save an optional bio. |
| Paper portfolios | Each profile starts with one Default portfolio. Add and rename portfolios, set a decorative symbol, select a portfolio on the chart, and view its equity, day change, positions and ledger. The existing live account becomes the first Default portfolio with its history intact. |
| Live chart and feed | AAPL snapshots from Webull when entitled (subscription denied at last check), local SQLite recording, WebSocket chart updates, reconnection, source age and connection status. Regular-session OHLCV aggregation at 1m, 5m, 15m, 1h and daily intervals. Candle completeness and unknown volume are shown explicitly. |
| Chart controls | Price and volume panes, synchronized range and interval controls above and below, 1H/1D/5D/1M/All presets, drag, zoom and reset. Pop-out windows for chart, candle inspector and quote. |
| Candle inspection | Hover, click or select a timestamp. View open, high, low, close, volume, completion and indicator values. Expand the candle table and SMA crossover history on demand. |
| Indicators | Short and long SMA with editable windows and crossover arrows. Compact hideable settings and saved named SMA, rolling price range, EMA, MACD, RSI and session VWAP. Separate MACD and RSI panes, overlay visibility controls, independent SMA markers, interval guidance, warm-up counts and partial-session VWAP notices. |
| Recorded replay | Choose a recording and two inclusive UTC dates. Play by minute, pause or step one receipt. Chart restores the active replay in this tab. Yahoo archives remain separate. Inspect both source time and receipt time. Change chart intervals at the current observation. Replay accounts are separate from the live paper account. |
| Manual paper trading | Simulated buy, sell, close, hold and wait actions. Share quantities, order status and fill details, duplicate-safe retry, cash and positions, realized/unrealized/total P&L, and valuation history. Orders use the next eligible observation under the documented zero-fee fill model. |
| Paper automation | Opt-in live and replay controls. Confirmed 1-minute SMA crossover strategy, frozen chart evidence, AI analyst and reviewer, backend validation, duplicate suppression, simulated order and fill tracking, and decision history with call times and saved captures. |
| Manual AI chart analysis | Select a completed candle from live or recorded data. Ask about chart freezes the chart and shows analyst and reviewer answers, the independent crossover check and UTC call times. This action creates a saved analysis without placing an order. |
| Backtest | Run historical SMA crossovers on a single recording, inspect orders, fills, skips and performance. See [execution rules and evidence](backtesting.md). |
| Decision chat | Discuss a saved decision and linked simulated outcome with bounded follow-up history. No order tools. |
| Decision voice | Open a saved decision by ID or its voice link. Review the summary, start or end a microphone session, and discuss the decision with OpenAI over WebRTC. |

## Removed from the running app

- The synthetic CSV chart and `?source=sample` mode. `GET /api/history` now returns recorded market candles, including an empty list when there is no recording.
- The class exercise that labeled two one-minute candles and asked for long, short or wait. Its UI, routes and dedicated runner were removed. The workstation now uses the existing completed-candle analyst and reviewer workflow for **Ask about chart**.
- Constructed observations and fixed AI replies still exist in the automated tests, where the workstation runner uses a disposable SQLite database. Historical assignment prompts, screenshots and existing local records are retained.

## Current boundaries

The live dashboard tracks AAPL. Session aggregation uses the existing 2026 Nasdaq regular-session calendar. Brokerage execution, option chains, options paper trading, extended-hours charting and alerts are outside the current workstation features.
