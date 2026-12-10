[GitHub repository](https://github.com/soumetsu/bullward/tree/codex/ai-automation)

[Application commit tested for this report](https://github.com/soumetsu/bullward/commit/2d343b6e896c116bade55ec5c94fe2c402d2766e)

Since my last report, I connected Bullward's chart analysis to simulated trading agents. I can run an SMA crossover strategy on up to 30 tickers or have OpenAI review each signal. The analyst gets a saved chart image, indicators and paper account details. A second agent checks the proposal. Python verifies the crossover, timing, cash and shares before an order can fill on a later trade.

I can set risk in Paper Trade automation or in chart chat with `/risk`. Conservative buys one share only when flat, balanced uses my usual sizes, and aggressive triples them. In a controlled test, aggressive mode bought three shares each of SPY and MSFT and left $940 of $1,000. I also tested a live OpenAI chart review and two spoken Gemini Live questions using synthesized speech. Voice transcripts stay in chat history. Text and voice can check paper portfolios, look up Webull prices and inspect charts.

I added watchlists, portfolio imports and deletion, manual limit and stop orders, and fill alerts. Both CSV layouts imported the same 30 holdings and preserved opening P&L. The dashboard ranks holdings by value and shows returns since import until a daily comparison is available. Automation shows ticker logos, two-decimal returns and today's orders by default.

In my .env file, I not only have webull's api services, but also a papertrade specific one. I was able to have it access my account, and place a trade (paper trade, not real). This does prove functionality, but is currently unused for now.

The production build and browser SmokeTest passed, as well as audio.

Overall, i made some significant UI changes, as well as added multiple features, such as importing CSVs, as well as numerous other features present in different brokerages.

[Import and trading checks](scripts/check_desk.py) · [Design decisions](docs/design-pipeline.md) · [Verification notes](docs/verification.md) · [Chat screenshots](docs/screenshots/chart-chat-history/) · [Backtest results](docs/backtesting.md) · [Demo steps](docs/demo.md)
