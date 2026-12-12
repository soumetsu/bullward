[GitHub repository](https://github.com/soumetsu/bullward/tree/codex/ai-automation)

[Published application before the local options update](https://github.com/soumetsu/bullward/commit/2d343b6e896c116bade55ec5c94fe2c402d2766e)

[Recording link:](https://drive.google.com/file/d/1nFtC_C2AJxeLWczwBWU-3mEy1Hrsj_QM/view?usp=sharing)

I connected Bullward's chart analysis to simulated trading agents. I can run an SMA crossover strategy on up to 30 tickers or have OpenAI review each signal. The analyst gets a saved chart image, indicators and paper account details. A second agent checks the proposal. Python verifies the crossover, timing, cash and shares before an order can fill on a later trade.

I can set risk in Paper Trade automation or in chart chat with `/risk`. This can also be done in the UI. Buying with conservative risk gets one share only when flat, balanced uses my usual sizes, and aggressive triples them. In a controlled test, aggressive mode bought three shares each of SPY and MSFT and left $940 of $1,000. I also tested a live OpenAI chart review and two spoken Gemini Live questions using synthesized speech. Voice transcripts stay in chat history. Text and voice can check paper portfolios, look up Webull prices and inspect charts.

I added watchlists, portfolio imports and deletion, manual limit and stop orders, and fill alerts.  The dashboard ranks holdings by value and shows returns since import until a daily comparison is available. Automation shows ticker logos, two-decimal returns and today's orders by default. The app also takes in CSV file exports with holdings (from brokerages, or yahoo finance).

I linked my Webull paper portfolio and added an options chain, inspired by fidelity. My earlier SPY paper fill appeared in the imported history. Webull accepted stock and option previews. I tested automated routing with a simulated provider. The sandbox option quotes were 15 minutes delayed.

The production build and browser SmokeTest passed, as well as audio.

Several future plans still need to be implemented.
- More options strategies
- More strategies for AI agents to use
- Importing live accounts
- Importing Charles Schwab API


Some limitations are:
- Huge delay (15 min) for options chains
- Overall UI could be improved

[Options checks](scripts/check_options.py) · [Webull limitations](docs/webull.md)

[Import and trading checks](scripts/check_desk.py) · [Design decisions](docs/design-pipeline.md) · [Verification notes](docs/verification.md) · [Chat screenshots](docs/screenshots/chart-chat-history/) · [Backtest results](docs/backtesting.md) · [Demo steps](docs/demo.md)
