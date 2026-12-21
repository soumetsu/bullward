# Prompt 80 — One long-running automation per portfolio, daily history, switching limits, running indicators

Date: December 18, 2026

Owner prompt:

> During automation, what would be the best practice for the whole entire process? have different saved automations that have a historical record, or onoe that just keeps going, pauses after market close, and continues? with the different strategies, could it be put all into one automation button, where every day/every hour or every event the strategy changes?

The coordinator recommended one long-running automation per portfolio with each trading day recorded as its own history entry, templates instead of per-day saved automations, layered strategy re-selection (daily, intraday, events) with limits on switching, and server-side loss limits. The owner replied:

> Yes, do it.
>
> I like the one-long running automation per portfolio. For the "per portfolio" part, make sure that multiple automations can run per account; one per portfolio. Have some subtle indicator, wherever a portfolio is present, that an automation is currently on (or how many automations there are).

## Starting point

Build on `main` after Prompt 78 D and E and Prompt 79 D2, E2 and F are merged (schema v11 by then). This prompt adds schema **v12**.

Already in place after the merge:
- One enabled live run per portfolio (`one_active_paper_run` unique index).
- The engine serves every enabled run.
- E's single Auto mode with AI-selected strategies, 30-minute rechecks and the `strategy_selections` history.
- Each position records the strategy that opened it (`entry_strategy`).
- E2's Pause, Resume with the feasibility check, and automatic pause after downtime.
- The `automated_symbols` field on portfolio summaries and the `AUTO` tag on the portfolio switcher face.

## Scope

1. **Long-running automation and lifecycle states.**
   - Each portfolio has one automation that keeps going day after day.
   - States: Running, Waiting for the open (automatic after the close, showing the next open from `exchange-calendars`), Paused (E2) and Stopped.
   - Waiting for the open never needs a resume and never counts as a paused session.
2. **Daily cycle.**
   - Before the open:
     - run the feasibility check;
     - reset the daily counters;
     - run the day's strategy selection (Tier 2 and out of band, with a deterministic fallback).
   - At the close:
     - the existing flatten for scalp and intraday;
     - a Python-computed day entry;
     - an optional AI review of the day, text only.
   - Overnight, swing positions keep their exits.
3. **Daily history.**
   - One entry per automation per session with these figures: P&L, fees, trades, win rate, drawdown, strategies active, switches with reasons, settings version, and the comparison with SPY.
   - A track-record summary over the whole automation: net P&L, cost drag, max drawdown, profit factor, expectancy (R), Sharpe and Sortino. These are the figures for the real-money checklist's pass bar.
4. **Settings versions.** Safe edits to a running automation create a new version inside it instead of replacing the run. Changes affect new entries only. Positions, orders and days reference their version.
5. **Templates.** Saved setups per account that start an automation on any portfolio. Templates have no history of their own.
6. **Strategy switching rules.**
   - When strategies are chosen:
     - daily selection before the open;
     - intraday rechecks that only confirm by default;
     - event rechecks for material news, a volatility jump or a strategy's loss limit.
   - Remove the forced hourly re-pick.
   - Python enforces three limits on top of the model's pick:
     - a margin a new strategy must beat the current one by;
     - a minimum time a strategy stays active;
     - a cap on switches per session.
   - Each strategy's live record (Python-computed) is shown to the selection and on the desk.
7. **Server-side risk limits.** These meet the real-money checklist's item 2.
   - Per portfolio:
     - a daily loss limit;
     - a maximum number of open positions;
     - a maximum position size.
   - Hitting the loss limit blocks new entries for the rest of the session and cancels pending automated entry orders. Exits keep running.
   - An optional account-wide daily loss limit.
   - A "Pause all automations" action for the account.
   - All limits are adjustable in Advanced settings (owner preference of December 15).
8. **Several automations per account.**
   - Each portfolio in an account can run its own automation at the same time.
   - Starting one never stops another.
   - The desk lists the account's automations so the user can switch between them.
9. **Running indicator wherever a portfolio appears.**
   - The indicator is subtle and shows the state: running, waiting or paused.
   - Where several portfolios are grouped (All portfolios, the account menu, lists), show a count.
   - It comes from one backend field, styled like a brokerage terminal, in light and dark themes, without shifting the layout.

## Defaults to confirm with the owner (adjustable in the app)

- **Daily loss limit by risk level:** conservative 1%, balanced 2%, aggressive 3% of start-of-day equity.
- **Position limits:** at most 5 open positions; one position at most 20% of equity.
- **Account-wide daily loss limit:** off.
- **When the daily loss limit is hit:** block new entries and keep the stops. Positions are not sold automatically.
- **Minimum time a strategy stays active:**
  - scalp and intraday: the rest of the session;
  - swing: 3 sessions.
- **Switches:** at most 2 per ticker per session.
- **Before the open:** the routine starts 15 minutes before the open.

## Coordinator plan

| Task | Model | Scope |
| --- | --- | --- |
| G. Lifecycle, daily cycle, history, versions, templates, switching limits, risk limits (trading logic) | Strongest available: Codex `gpt-6.2-sol` high (Fast off) or Claude Opus 5.5 high | Scope 1–7 and the backend and desk parts of 8 |
| H. Running indicators and the account's automation list | Codex `gpt-6.1-sol` or Claude Sonnet 5.5 | Scope 9 and the list in 8 |
| Review | The other model family, read-only | G gets the strongest reviewer |

Detailed worker specs: `.bullward-local/specs/p80-G-standing-automation.md` and `p80-H-automation-indicators.md` (git-ignored).

## December 20 execution note

The owner approved the standing model and defaults. Task G runs in the combined integration child after D3, E3 and Demo. v12 already stores E3, so use v13 and test upgrades from prior versions. Keep day history independent of Prompt 82. Task H owns the portfolio indicator surfaces and reads the G lifecycle helper. Back up and verify the combined diff and untracked sources before editing. Run isolated targeted checks and browser smoke for G, and defer the full combined gate until after H.

## Task H integration follow-up

Use Task G's standing lifecycle in each portfolio summary and scope the workspace response and account counts to the current profile. Reuse a compact indicator across portfolio surfaces. Verify independent portfolio navigation, running, paused and next-open changes in both themes at desktop and 390px. Complete the isolated integration gate for v13, including the existing Demo and standing flows.
