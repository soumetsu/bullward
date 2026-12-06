# Historical SMA crossover test

Open **Backtest**, select one recording, choose inclusive UTC dates and set two positive windows with the short one smaller. **Run backtest** shows signals, skipped actions, order status, fills, balances and final performance. Runs read SQLite without modifying any portfolio. Results last in the page. The CLI prints JSON for saving or inspection.

## Reproduce the two-hour AAPL audit

From the project root with the original local database, run the following command. The CLI and `POST /api/backtest` take an exclusive end timestamp. The receipt ceiling fixes the recording against subsequent inserts. Omit `--summary` for every candle, signal and fill.

```powershell
python -m backend.backtest AAPL yahoo_finance 2026-12-03T14:30Z 2026-12-03T16:30Z --through-id 207555 --summary
python -m scripts.check_backtest --recorded
```

| Measure | Observed |
| --- | ---: |
| Archived receipts / excluded | 8,133 / 294 |
| Completed one-minute candles | 119 |
| SMA 2 / 3 crosses, orders, fills | 42 / 42 / 42 |
| Starting cash | $1,000 |
| Final cash and equity | $999.8276 |
| Shares held | 0 |
| Realized / unrealized P&L | −$0.1724 / $0 |
| Return | −0.01724% |

The independent check recomputes each average from slices of the same completed closes using decimal arithmetic and compares crossover directions and timestamps. Without the private recording, run `python -m scripts.check_backtest` for constructed data, including an open position, a stale quote, a second provider, a frozen prefix and a closed trade.

## What the simulation assumes

- Process receipts by UTC time and row ID. Use only positive regular-session prices in the selected range available by the close of their market minute. Ignore future timestamps, late quotes after close and changes to already decided candles. In-time revisions can replace earlier quotes. Missing minutes stay empty. The first receipt reaching a minute boundary triggers evaluation. The final forming minute cannot signal.
- Use the last eligible price by market time in each completed minute. Both windows need enough observed closes. Equality preserves the last strict ordering. The first ordering establishes a baseline. A change from below to above buys one share if flat. The reverse sells it if held. Windows can span sessions. Only one order may be pending. This benchmark uses no AI.
- Submit at the decision receipt. Require a strictly later receipt with a market timestamp at or after submission, before session close. A pending order can expire or remain unfilled at the end. Check cash and holdings again at the observed fill price. Assume full fills, zero commissions, spread, impact, taxes and slippage. No leverage, shorts or forced liquidation.
- Purchases add to cost basis. Sales realize proceeds minus average cost of the shares sold. Unrealized P&L equals the remaining position at its last eligible price minus remaining cost. Equity equals cash plus position value. Return divides equity change by starting cash.

The earlier handoff sampled replay checkpoints and used different fill eligibility. Its small gain and this small loss show how sensitive the result is to timing. A later chart can also include corrections unavailable at decision time. This single recording checks execution and accounting under the stated assumptions. It cannot establish a durable trading advantage, real fill quality or performance on unseen periods.
