[GitHub repository](https://github.com/soumetsu/bullward/tree/codex/ai-automation)

[Application commit tested for this report](https://github.com/soumetsu/bullward/commit/acd00be033482cea75cc08f56d01399f36623cd3)

This is my app, Bullward. Since my last report, I've added stock search, the ability to hold multiple stocks in the same paper portfolio, and a chat window that keeps track of previous conversations. I can ask the chatbot to explain a rule, look at the chart, or compare its current assessment with an earlier one. I also added Gemini Live so I can talk to the assistant and come back to the conversation in the same chat history.

One of the main things I worked on was connecting the agents to paper trading. I added an optional scanner that checks for a crossover between the short and long simple moving averages (SMAs). If there's no crossover, it skips the two chart analysis calls. If there is one, the analyst gets a saved image of the chart along with the market data, indicators, cash and shares. A second agent reviews the proposed action using that same snapshot.

I wanted to be able to go back and see why a trade did or didn't happen. Python checks the signal, the reviewer's answer and the paper account before allowing an order. A buy needs an upward crossover, and a sell or close needs a downward one. An approved order can fill at a later recorded price. I can compare the decision with the actual fill, cash and shares. All trading is simulated.

I can now run paper trading on SPY or several stocks at once. I can use just the SMA crossover without spending tokens, or have OpenAI review the chart. I also added manual limit and stop orders, fill notifications, and an order history I can filter by ticker or status.

The live chart and automation page show whether auto trading is on. I can see each position next to the order history and compare daily and overall gains in dollars and percentages. Selling my last share still leaves that day's gain or loss in the daily result.

I added a way to change how much risk the bot takes through chart chat. I can type `/risk` to check the selected portfolio or `/risk aggressive` to triple the usual order sizes. Conservative only buys one share when I have none, and balanced restores the usual sizes. I kept the setting in the backend so an old chat message or a model reply can't change it. In a test with controlled replies, aggressive mode bought three shares each of SPY and MSFT and left $940 out of $1,000. The crossover and account checks still applied.

I added watchlists to each user account. I can tag a list with a paper portfolio or leave it separate. Both of my CSV exports imported the same 30 stocks. I used the reported gain or loss to work out the opening cost, so importing a portfolio keeps its existing P&L without making up past trades.

I kept voice separate from order execution. When I start voice, Gemini gets the selected completed candle, available indicators, recent messages and recent paper activity. This lets me ask why an order was skipped. If I want it to see newer activity, I have to restart the voice session.

In an earlier replay check with controlled AI replies, the app bought one share at $7, leaving $993 out of $1,000. Repeating the same request didn't buy another share, and a separate proposal was vetoed. The [chat comparison screenshots](docs/screenshots/chart-chat-history/03-comparison.png) also show a controlled example where the answer changed from HOLD to WAIT. The updated frontend built successfully, the changed Python files compiled, and both local services responded after startup.

I also tried the live APIs. On a recorded test chart, the OpenAI scanner picked up an upward crossover, the analyst chose BUY, and the reviewer accepted it. That check didn't place an order. In a separate test, Gemini answered two spoken questions about a simulated purchase and correctly reported two shares and $700 remaining. I used synthesized speech. The browser checks also verified saved transcripts and in-app fill alerts.

I also tested Webull's separate PaperTrade API. The preview estimated $715.99 for one share of SPY. Webull reported the simulated market order filled at $716.02. That purchase stays in Webull's sandbox. Bullward keeps its own simulated order history.

I checked out the linked application commit from GitHub without my local keys or database. I reused my installed packages. The production build and the browser SmokeTest passed. The [verification log](docs/verification.md) records the checks and which responses were simulated.

Things I still need to finish or verify

- The automation tab has to stay open. I still want to observe several stocks trading through a full market session.
- I need to demonstrate voice with my microphone and speakers and check desktop notifications on my machine.
- I still need to record the demonstration and process screencast.

[Import and trading checks](scripts/check_desk.py) · [Design decisions](docs/design-pipeline.md) · [Verification notes](docs/verification.md) · [Chat screenshots](docs/screenshots/chart-chat-history/) · [Backtest results](docs/backtesting.md) · [Demo steps](docs/demo.md)
