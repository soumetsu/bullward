# Prompt 82 — Daily automation performance review (for the owner, the backend and the AI)

Date: December 18, 2026

Owner prompt (after a large automation run on the Webull paper account, market closed):

> I recently did a big run with automation on the paper account (WEBULL actual one). Market is closed now; I want to add a feature (or plan to); Analyze daily performance of automation. This will be for both the user to see, and for the backend to keep track of and the AI to take note of.
>
> Note though: Use slightly lower effort for codex for UI. Have it read less context.
>
> Have it wrap up any tasks and finish it. Any additional work needed/progress will only be noted and resumed later, or stopped.

Status: planned only. Not dispatched. Builds after the D/E/F merge (see `handoffs/current.md`).

## What today's run looked like (manual read of the live database, Dec 18)

- Scalp automation on the Webull paper portfolio, started 1:53 PM ET, AI strategy mode, risk level aggressive.
- 10 option round trips (calls on QQQ, SPY, AAPL, AVGO, one AAPL put; all expiring Dec 21), about $40–45k each, up to 4 open at once.
- Net on those 10: about −$18.7k before fees (4 wins +$13.1k, 6 losses −$31.7k).
- A Dec 16 AVGO stock position hit its take-profit today for about +$20.6k. Tracked positions closed today net about +$1.9k (profit factor 1.06).
- Things a daily review should catch on its own:
  - Every option exit was a trailing stop. The trail is 20% from the high, while sizing assumed the 35% hard stop, so real risk per trade was smaller than budgeted.
  - Option stops, targets and trails came from fixed percentages. The scalp profile's ATR stop/target and its 12-bar max hold did not show up in the exit plans; holds ran 14–78 minutes. This needs checking against the E fixes before Prompt 80.
  - Four entries fired within one second at 3:24 PM, all bullish on correlated tickers.

These numbers come from local position records, not a Webull statement. Fees are not included.

## Scope

1. **Day report (Python only).**
   - One report per portfolio per session, built after the close and after fills reconcile.
   - Can be rebuilt for any past session, so today's run gets a report.
   - Figures:
     - realized P&L, fees (estimated and labeled when Webull does not give them), trades, win rate, average win and loss, profit factor, expectancy in R, max intraday drawdown and peak exposure;
     - hold times and the exit-reason mix;
     - breakdowns by ticker, strategy, horizon, direction and time of day;
     - entry slippage against the decision price;
     - the day compared with SPY and with each ticker's own move.
   - A "planned vs actual" check flags trades whose exits did not follow the automation's settings (max hold, flatten time, stop and target source) and orders that do not match Webull fills.
2. **AI day review (Tier 2, text only).**
   - Runs once per report, out of band, under the daily spend cap.
   - Input: the Python figures and an anonymous trade list (percentages and R, no account size, no account, portfolio or profile IDs).
   - Output, validated against a schema:
     - a short summary;
     - what worked and what did not;
     - up to 5 lessons tied to a registered strategy, ticker, horizon, time window or exit rule;
     - optional settings suggestions, clamped to registered settings and bounds. These are shown only, never applied automatically.
   - If the model fails or is capped, the report stands alone with "AI review unavailable".
3. **The AI takes note.**
   - Lessons are stored with an expiry (10 sessions by default).
   - Before the open, strategy selection gets a compact block: the last 5 sessions' Python figures for each strategy and ticker, plus active lessons. This is data only; Tier-1 gates do not change.
   - The owner can dismiss a lesson, and dismissed lessons are no longer sent.
4. **Track record.** Running totals over all reports for a portfolio: net P&L, cost drag, max drawdown, profit factor, expectancy (R), Sharpe and Sortino. These feed the real-money checklist's pass bar.
5. **Owner view.**
   - A Daily review section on the automation desk:
     - a session strip with colored P&L;
     - the day's KPIs and a comparison with SPY;
     - the day's equity curve with entry and exit marks;
     - a trade table, breakdowns, planned-vs-actual flags, and the AI review with lessons the owner can dismiss.
   - A short "Yesterday" line wherever the portfolio's automation shows.
   - Professional terminal style.

## Relation to Prompt 80

Prompt 80's close-of-day entry, AI day review and daily history (its scope 2 close part and 3) move here. Prompt 80 G reuses these reports and adds the settings-version and switch fields to them. Recommended order: D/E/F merge, then 82, then 80.

## Defaults to confirm

- **AI provider for the day review:** OpenAI (recommended). It is analysis that feeds the strategy recommender, and the routing rule keeps the Analyzer and recommender on OpenAI. Fallback is a deterministic skip, not DeepSeek. Alternative: DeepSeek, which is cheaper.
- **Lessons feed tomorrow's strategy selection automatically** (recommended), with dismiss. Alternative: display only.
- **Report time:** 15 minutes after the exchange-calendar close (1:15 PM on half days), plus a manual rebuild.
- **Lesson expiry:** 10 sessions.

## Plan

| Worker | Model | Scope |
| --- | --- | --- |
| I. Day report, AI review, lessons, track record, API (backend) | Codex `gpt-6.2-sol` high, Fast off | Scope 1–4 |
| J. Daily review UI | Codex `gpt-6.2-sol` medium, Fast off, narrow reading list (owner: lower effort and less context for UI) | Scope 5 |
| Review | The other model family, read-only | I gets the strongest available reviewer |

Detailed worker specs: `.bullward-local/specs/p82-I-daily-review-backend.md` and `p82-J-daily-review-ui.md` (git-ignored). J starts after I's API contract is in place, or works from the contract in its spec against mocks.
