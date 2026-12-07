# Bullward feature inventory

| Area | Current features |
| --- | --- |
| Webull PaperTrade | Read-only account and bar check on Technical. Separate chart with indicators, all sessions, automatic minute refresh and persistent local history. Sandbox data stays outside simulated execution. |
| Dashboard and Technical | Home shows the Eastern clock, scheduled session, timestamped AAPL change and clickable portfolios. Technical separates cached history, archive coverage, provider polling, local simulation and untested services. |
| User accounts | Create, switch and edit a local user identity, picture and bio. The User accounts page links directly to Paper portfolios. Each user starts with a default paper portfolio. |
| Paper portfolios | Each profile starts with one Default portfolio. Add and rename portfolios, set a decorative symbol, select a portfolio on the chart, and view its equity, day change, positions and ledger. The existing live account becomes the first Default portfolio with its history intact. |
| Live chart and feed | Webull AAPL minute history, session selector, SQLite caching and WebSocket chart updates. Regular, premarket, after-hours, overnight and combined views support 1m, 5m, 15m, 1h and daily intervals. Direct updates require OpenAPI permission. |
| Chart controls | Price and volume panes, synchronized range and interval controls above and below, 1H/1D/5D/1M/All presets, drag, zoom and reset. Pop-out windows for chart, candle inspector and quote. |
| Candle inspection | Hover, click or select a timestamp. View open, high, low, close, volume, completion and indicator values. Expand the candle table and SMA crossover history on demand. |
| Indicators | Short and long SMA with editable windows and crossover arrows. Compact hideable settings and saved named SMA, rolling price range, EMA, MACD, RSI and session VWAP. Separate MACD and RSI panes, overlay visibility controls, independent SMA markers, interval guidance, warm-up counts and partial-session VWAP notices. |
| Recorded replay | Choose a recording and two inclusive UTC dates. Play by minute, pause or step one receipt. Replay restores its position in this tab. Yahoo archives remain separate. Inspect both source time and receipt time. Change chart intervals at the current observation. Replay accounts are separate from the live paper account. |
| Manual paper trading | Simulated buy, sell, close, hold and wait actions. Share quantities, order status and fill details, duplicate-safe retry, cash and positions, realized/unrealized/total P&L, and valuation history. Manual orders can use a pinned recorded trade or wait for the next eligible observation. |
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

The live dashboard tracks AAPL using the 2026 Nasdaq calendar. Brokerage execution, option chains, options paper trading and alerts are outside the current workstation features.
