# Prompt 89 — Paper market orders in regular hours only, and the index comparison

> Local paper market orders should fill only in regular hours. For local (non webull) paper during non-regular hours, have the ability for limit/non market orders during that non-regular hour period.
>
> Add the S&P 500 and other index comparison.

Decisions while building it:

- A local market order placed outside regular hours is accepted and waits for the next regular open. It never fills at a trade from another session. Replay keeps its own rules.
- Outside regular hours the order window offers a limit order in the hours that trade now. A stop order becomes a market order when it triggers, so it stays in regular hours.
- Automation's local exits follow the same rule: they wait for the open, as they already do at Webull.
- The comparison is rebuilt on the current code instead of merging the unfinished branch of Prompt 79. It has two parts: tickers against the S&P 500, Nasdaq-100, Dow and Russell 2000 on the chart page, and a paper portfolio against the same indexes on the dashboard.
- A Webull paper account is compared by the daily values that automation recorded. LIVE accounts are not compared, because their deposits are not known.
