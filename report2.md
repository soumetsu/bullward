[GitHub repository](https://github.com/soumetsu/bullward)

[Latest commit](https://github.com/soumetsu/bullward/commit/b43e09c6b6b2c81c4dac5baef6cdca589330d5c0) (current version, update after the backtest and verification are added)

Video Link (Google Drive): [add the accessible 30-second to 1-minute Part 4.2 recording]

This is my app, Bullward. It shows an Apple candlestick chart using Yahoo Finance in Python and TradingView's Lightweight Charts. I can replay recorded market activity and inspect individual candles. For this part I added short and long simple moving averages and crossover markers. I use completed candles for signals so a crossover cannot fire while a candle is still forming.

Features I added were SMA crossover paper automation, paper accounts, and order and P&L history. The simulator starts with $1,000 and uses the next eligible recorded price for fills with zero fees. It checks cash and shares before filling and tracks realized and unrealized P&L. The browser and SQLite agreed on three fills, $1,025 ending cash, zero shares, and $25 realized profit in a controlled accounting example. The SMA tests checked hand-calculated values, compared each completed replay prefix with the full calculation, and checked that unfinished candles produced no signal. The workstation browser check runs on GitHub pushes.

[Execution assumptions](https://github.com/soumetsu/bullward/blob/b43e09c6b6b2c81c4dac5baef6cdca589330d5c0/README.md#indicators-and-paper-account) · [Verification notes](https://github.com/soumetsu/bullward/blob/b43e09c6b6b2c81c4dac5baef6cdca589330d5c0/docs/verification.md) · [Passing GitHub Actions run](https://github.com/soumetsu/bullward/actions/runs/46927855614)

What I still need to finish for this part is one repeatable SMA crossover backtest. I can use one recorded AAPL session and the same simulator, walk forward by receipt time, and make decisions only after a candle closes. I need to show the resulting trades and account performance, including starting and ending equity, realized and unrealized P&L, and return. I’ll explain what the run shows under the simulated execution rules and what remains uncertain with fees, slippage, and other sessions. I also need to compare both SMA series and crossover timestamps with an independent reference on the same candles. The existing replay-prefix check will support that comparison.

Backtest results and evidence: [add the actual date range, SMA windows, trades, account results, and verification link after running the backtest]

I have a range of features and tools I still want to implement:
- Usage of Webull's tools
- Implementation of after-hours, pre-market, and overnight hours, with possible trading within extended market hours
- Tweaking paper trading to simulate different fills and spreads for orders
- Options trading within paper trading
- Giving the chatbot more access, including suggesting strategies and setting chart markers or actions based on user input, with limits
- Overall UI improvement
