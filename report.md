[GitHub repository](https://github.com/soumetsu/bullward)

[Latest commit](https://github.com/soumetsu/bullward/commit/004bc2361e7d130488eedb7009cd757cb314cded)

[Video Link (Google Drive)](https://drive.google.com/file/d/1E3kRhcJmZuikrgcxdeg11YV1FaO063Bs/view?usp=drive_link) 

This is my app, Bullward (probably will change it). It consists of a candlestick chart of a live trading session (Apple), using yahoo-finance in python, as well as trading view's lightweight charts. Recorded market activity can be replayed, and individual candles can be inspected. 



Features I added were pop-out windows, as well as collapsible candle data/crossover history (front-end). The ask about chart feature uses OpenAI to analyze the most recent candles (two 1-minute candles), and states whether shorting, buying, or waiting is recommended. Need to show a better way of tracking the cost. There is also SMA (short and long) tracking, which will show markers on the chart (toggled on by default).

I have a vast range of features and tools I want to implement;
- Usage of Webull's tools (The API key provided by them thanks to webull premium is implemented in my .env file, but isnt used yet)
- Implementation of After-hours, pre-market, and overnight hours (as well as possible trading within extended market)
- Tweaking paper trading to simulate different fills/spreads for orders
- Options trading within Paper trading (this is where the above will be noticed the most)
- More Indicators (VWAP will be the first one)
- The chatbot will have more access than just asking about the chart; i want it to suggest different strategies, as well as able to interact with the app itself (automatically set different markers or actions based on user input). Will obviously have limits.
- Overall UI improvement.
