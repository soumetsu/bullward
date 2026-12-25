# Prompt 90 — The small unfinished chart and dashboard features

> Fix, add, and incorporate the unfinished features into the current bullward. Make any needed changes/improvements.  remove that worktree, commit afterwards.

The unfinished features are the leftovers of Prompt 79 (branch `p79-compare-ux`) that Prompt 89 did not rebuild: a market clock with a countdown, day and 52-week range bars, the biggest movers of the watchlists, a quick way to add a ticker to a watchlist, and a key that jumps to the ticker search.

Decisions while building them:

- They are written anew on the current code. The old review found faults in them (a clock that asked the server every second, a menu outside the window on a phone, dark colors that did not apply, a 52-week range without today's price); each is avoided and tested.
- The clock comes with the market-day notices, which are read once a minute already. The browser counts down by itself. A closure that only Schwab reports counts too.
- The ranges come from the quote the stock panel loads anyway. Without the numbers a bar is left out.
- A ticker is added to or removed from a watchlist in one step on the server, so two open windows cannot undo each other. The Watchlists page uses the same step.
- Only tickers that traded on the latest trading date count as movers.
