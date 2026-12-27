# Prompt 92 — Portfolio history from the average prices, and a check of all holdings

> For "Portfolio against the market", when using paper/imported/any live/paper account, make sure to use the historical performance (the ones with CSVs imported should have the P&L, and average prices of each stock, so it should have some historical performance to track.
>
> For the trade analyzer, add the ability to check an entire portfolio's stocks/holdings (mainly for ones that arent automated)
>
> Afterwards, merge and restart. Finally, i want to push into main and clear context soon.

Decisions while building them:

- A holdings file has average prices and gains, but not the days of the purchases. So two things are shown side by side: the line over the chosen range, which counts the imported shares as if they had been held all along and is dashed until the import, and the real gain since the purchase from the average prices.
- The same holds for LIVE accounts, whose earlier trades and deposits Bullward does not know: the line is what they hold today, over the whole range.
- A Webull paper account keeps its recorded daily values, which are its real history. Its gain and holdings come from its last saved snapshot.
- The check of the holdings is made of fixed rules, the same as the Analyzer's long-term rules. OpenAI only explains the result and gets rounded percentages, also for paper accounts.
- An automated portfolio can be checked too, but the page says that its automation manages the exits, and it is not the one chosen first.
