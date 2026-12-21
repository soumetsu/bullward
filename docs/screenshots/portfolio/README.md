# Bullward screenshot timeline

The dates identify Git revisions. The images show Bullward screens populated with synthetic data. Quotes, account balances, feed status, and strategy results are demonstration values.

| Revision date | Git revision | Screen | Provenance |
| --- | --- | --- | --- |
| 2026-11-12 | `e7a6efd` | [01 · Minute candles](01-minute-candles.png) | Isolated frontend export showing the sample candlestick and volume chart with its OHLC inspector. |
| 2026-12-01 | `e49d1d2` | [02 · Chart workstation](02-chart-workstation.png) | Isolated export with a synthetic candle stream, interval and range controls, and the candle inspector. |
| 2026-12-08 | `64ac907` | [03 · Chart chat comparison](03-chart-chat.png) | Original portrait [SmokeTest capture](../chart-chat-history/03-comparison.png) from the controlled `SMOKE` replay and scripted assessment comparison. |
| 2026-12-11 | `7039166` | [04 · Early paper automation](04-paper-automation.png) | Isolated export showing the earlier tab-based automation controls for a synthetic paper portfolio. |
| 2026-12-16 | `92de179` | [05 · Trade Analyzer](05-trade-analyzer.png) | Isolated export showing the initial trade idea form with a synthetic sizing portfolio. |
| 2026-12-18 | `c95128f` | [06 · Markets dashboard](06-dashboard.png) | Pinned export with synthetic ETF quotes and ticker tape. |
| 2026-12-18 | `c95128f` | [07 · Live chart](07-live-chart.png) | Pinned export in dark mode with synthetic SPY candles, volume and quote data. |
| 2026-12-18 | `c95128f` | [08 · Manual paper order](08-manual-order.png) | Pinned export of the terminal-style order pop-out with synthetic Level 1 quotes and a paper position. |
| 2026-12-18 | `c95128f` | [09 · Server-side paper automation](09-paper-automation.png) | Pinned export with a synthetic intraday scorecard applied to setup. Automation is stopped. |
| 2026-12-18 | `c95128f` | [10 · Strategy backtest](10-strategy-backtest.png) | Pinned export showing backtest setup and passing and failing scorecards from the repository’s synthetic sweep fixture. |
| 2026-12-18 | `c95128f` | [11 · Paper portfolio](11-paper-portfolio.png) | Pinned export with synthetic funding, performance, and positions. |

The new screenshots use unmodified frontend source from each listed commit. Headless Brave loaded built assets and fixture responses through DevTools interception, including a synthetic WebSocket snapshot for the chart. The chart-chat PNG is a byte-for-byte copy of the historical capture. The Analyzer frame shows configuration, and the backtest frame shows the saved-scorecard comparison. See [verification notes](../../verification.md#prompt-83--portfolio-screenshot-timeline-2026-12-20) for checks and scope.
