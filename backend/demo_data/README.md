# Demo historical bars

`bars.csv` contains the 218 shared daily trading sessions from January 3 to November 10, 2017, for SPY, AAPL, MSFT, AMZN, GOOGL, META and the other supported tickers NVDA and TSLA. The source is Boris Marjanovic’s [Huge Stock Market Dataset](https://www.kaggle.com/datasets/borismarjanovic/price-volume-data-for-all-us-stocks-etfs), listed as CC0. The OHLC data is adjusted for splits and dividends. Simulated prices use these adjusted values.

The extraction uses the per-symbol files from this [pinned mirror revision](https://github.com/shikha-aggarwal/machine_learning/tree/55e3b5b8b47ddd9e93fd3808ac3fff6c85e3b7ce/datasets/stock_data). File paths are `Stocks/<lowercase-symbol>.us.txt` and `ETFs/spy.us.txt`. Facebook traded as FB in 2017, so `Stocks/fb.us.txt` supplies the data for META. Keep rows within the date range inclusive, prepend the displayed symbol, and copy Date, Open, High, Low, Close and Volume as published. Omit OpenInt. Write UTF-8 CSV with LF line endings, header `symbol,date,open,high,low,close,volume` and symbols in the order given above. No interpolation or price transformations were applied during extraction.

SHA-256 of `bars.csv` is `e6e8d0dcf5ece469d817306829d4c3065ee74997a7c196acbd280e03dcaa5d1e`.
