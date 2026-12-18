# Bullward feature inventory

See the verification log for live and controlled evidence. Chart chat includes Gemini Live speech with transcripts in Recent chats. Paper automation can screen the active symbol with an OpenAI scanner before analyst and reviewer calls. See the README for setup and scope.

| Area | Current features |
| --- | --- |
| Webull PaperTrade | Read-only account and bar check on Technical. Separate chart with indicators, all sessions, automatic minute refresh and persistent local history. Sandbox data stays outside simulated execution. |
| Dashboard and Technical | Home shows the Eastern clock, scheduled session, dated market readings, combined open holdings across local profiles and clickable portfolios for the selected profile. Technical separates cached history, archive coverage, provider polling, local simulation and untested services. |
| User accounts | Sign up, sign in and sign out with a local username or email and password (scrypt hash, HttpOnly session cookie shared by tabs and pop-outs, sign-in throttling). Passwordless local profiles, including Default, keep working and can set a password later. A six-step welcome wizard saves goals, horizons, experience, brokerages, risk, instruments, tickers and AI level per account and can be edited from Profile & accounts. Switch account and sign out from the left menu. Local only: no email, password reset or TLS yet. |
| Paper portfolios | Each profile starts with one Default portfolio. Add and rename portfolios, set a decorative symbol, select a portfolio on the chart, and view its equity, day change, positions and ledger. The existing live account becomes the first Default portfolio with its history intact. One portfolio switcher everywhere shows account type, symbol, name, value and daily %. Positions on Paper Trade automation offers All portfolios with a portfolio badge per row, totals and sorting. |
| Live chart and feed | Webull US stock minute history, session selector, SQLite caching and WebSocket chart updates. Regular, premarket, after-hours, overnight and combined views support 1m, 5m, 15m, 1h and daily intervals. Direct updates require OpenAPI permission. |
| Chart controls | Price and volume panes, synchronized range and interval controls above and below, 1H/1D/5D/1M/All presets, drag, zoom and reset. Pop-out windows for chart, candle inspector and quote. |
| Candle inspection | Hover, click or select a timestamp. View open, high, low, close, volume, completion and indicator values. Expand the candle table and SMA crossover history on demand. |
| Indicators | Short and long SMA with editable windows and crossover arrows. Compact hideable settings and saved named SMA, rolling price range, EMA, MACD, RSI and session VWAP. Separate MACD and RSI panes, overlay visibility controls, independent SMA markers, interval guidance, warm-up counts and partial-session VWAP notices. |
| Recorded replay | Choose a recording and two inclusive UTC dates. Play by minute, pause or step one receipt. Replay restores its position in this tab. Inspect both source time and receipt time. Change chart intervals at the current observation. Replay accounts are separate from the live paper account. |
| Manual paper trading | Live and Replay support market, limit and stop market buys, sells and full closes. Cancel pending manual orders in the ticket. Market mode also offers hold and wait. Portfolio history shows requested prices, outcomes and P&L. |
| Paper automation | Opt-in live and replay controls. Confirmed 1-minute SMA crossover strategy, frozen chart evidence, AI analyst and reviewer, backend validation, duplicate suppression, simulated order and fill tracking, and decision history with call times and saved captures. |
| Manual AI chart analysis | Select a completed candle from live or recorded data. Ask about chart freezes the chart and shows analyst and reviewer answers, the independent crossover check and UTC call times. This action creates a saved analysis without placing an order. |
| Backtest | Run historical SMA crossovers on a single recording, inspect orders, fills, skips and performance. See [execution rules and evidence](backtesting.md). |
| Decision chat | Discuss a saved decision and linked simulated outcome with bounded follow-up history. No order tools. |
| Chart chat | Ask about rules, assess the current chart, or compare with the preceding eligible assessment of the same ticker, mode, and market source in this chat. Expand tool results and inspect the current assessment in Chart analysis. The circular launcher opens a drawer with editable suggestions and a left history list stored in this browser by profile. New chat starts a separate conversation. |
| Decision voice | Open a saved decision by ID or its voice link. Review the summary, start or end a microphone session, and discuss the decision with OpenAI over WebRTC. |

## Watchlists and imports

Profile watchlists accept typed symbols and CSV snapshots, with an optional portfolio tag. New portfolios can import opening positions, basis and cash. Portfolio history shows manual, SMA and OpenAI orders, prices and status. The Paper Trade automation page supports up to 30 tickers with shared simulated cash, in-app fill alerts and optional browser notifications.

## Removed from the running app

- The synthetic CSV chart and `?source=sample` mode. `GET /api/history` now returns recorded market candles, including an empty list when there is no recording.
- The class exercise that labeled two one-minute candles and asked for long, short or wait. Its UI, routes and dedicated runner were removed. The workstation now uses the existing completed-candle analyst and reviewer workflow for **Ask about chart**.
- Constructed observations and fixed AI replies still exist in the automated tests, where the workstation runner uses a disposable SQLite database. Historical assignment prompts, screenshots and existing local records are retained.

## Current boundaries

Live paper portfolios share cash across separate stock positions using the exchange-calendars schedule for Nasdaq regular sessions. Brokerage execution, option chains, options paper trading and alerts are outside the current workstation features.

The dashboard reads Webull stock marks from the workstation and requests Bitcoin and Ether from Webull OpenAPI. The St. Louis Fed's FRED service supplies daily S&P 500, Nasdaq Composite, Dow Jones Industrial Average and WTI spot oil observations and a daily crypto fallback. Each FRED label links to its series. The backend caches daily readings for 15 minutes and crypto snapshots for 30 seconds. These dashboard benchmarks are display-only.

## Chart ticker selection

On **Live chart**, type a ticker and press Enter. For company searches, click a suggestion or select one with the arrow keys and Enter. Choose a session beside the search field. The arrow beside the inspector symbol opens a separate window. Direct ticker entry also works when search is unavailable. The URL retains the ticker on reload and in chart pop-outs. Production and PaperTrade use separate Webull prices. The selected ticker supports assessment and regular-session automation. The automation page accepts multiple tickers. Choose light or dark mode in the header. Active streaming adds a warm tint. The inspector shows range statistics above collapsible candle details. Hide or show the inspector from the chart toolbar. Ask about chart opens analysis at the side. Chart chat resumes the conversation and New chat opens a fresh one.

Names come from the Nasdaq Trader US listing directory, with Google and Facebook aliases. Financial Modeling Prep supplies logos. Missing logos fall back to ticker initials. The live inspector compares the latest Webull trade with the previous close, independent of the selected historical candle. Replay retains its candle table and paging controls.

The live dot uses the exchange schedule, selected session, connection and newest underlying minute, even on a daily chart. Green requires an open selected session, active polling and a minute timestamp within three minutes. Amber indicates a possible delay or stopped updates, red indicates disconnection and gray indicates closure or unknown schedule. This freshness estimate can flag thinly traded stocks. Replay uses a playback triangle.
