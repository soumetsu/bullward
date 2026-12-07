[GitHub repository](https://github.com/soumetsu/bullward)

[Submitted application commit](https://github.com/soumetsu/bullward/commit/bef3373e67a91ba7e7df41bd9372eb036fe0702e)

Video Link (Google Drive): https://drive.google.com/file/d/1KFdqUmAZ--jPLeJB7u2ESVuD3_NJ_8ac/view?usp=drive_link

This is my app, Bullward. It charts Apple's stock using Webull OpenAPI and TradingView Lightweight Charts. One other major change I completed was replacing Yahoo Finance with Webull's API (i have webull premium, and it comes with developer services). Yahoo Finance recordings are still available for replay and backtesting, as well as for legacy/archive purposes. 

Features I added include two SMAs and crossover markers, two-date replay, a historical SMA backtest, and paper portfolios with custom starting cash (1000 in this case), additional funds, and separate contribution and gain totals. My two-hour AAPL backtest produced 42 simulated fills and ended at $999.83 from $1,000. It used completed candles for signals and later recorded prices for fills, with zero fees or slippage.

I'm able to add different indicators, and toggle them on and off. 

I fixed replay restoration, enabled manual fills at the paused replay price, and reduced chart lag during zoom and drag (previously, it was unusable, and had a massive noticable delay when attempting to resize the chart, or even just scroll down). Enabling Nasdaq Basic Non-Display resolved Webull's production subscription error for regular, premarket, and after-hours data. This can be verified, as I've implemented indicators that state what is currently functional, or returning errors. 

I still plan to implement:
- Live overnight Webull data
- More realistic paper fills and spreads, plus paper options trading
- More chart and portfolio context for chat and voice
- More automated trading, both paper and live.

[Backtest results](docs/backtesting.md) · [Verification notes](docs/verification.md)
