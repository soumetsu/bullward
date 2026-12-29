# Prompt 96: Paper automation performance journal

## Owner request (December 29, 2026)

> While this is testing, is there any way to have this recordable better, and see historical performances? Both for the user to view and for development purposes here to improve on, automatically?

> Commit, merge, and push. Proceed with these changes, recommendations, and missing features.

The recommendations were the ones proposed in chat after the High-Risk Intraday test portfolio started: a per-trade journal, a Performance page,
an automatic digest for development sessions, a paper-vs-backtest check and an after-close AI review. The same message also asked to run
the recommended cross-model review of Prompt 95 and fix what it found.

## Scope agreed in chat

1. **Per-trade journal (background, no schema change)**: once per closed automation position, store `sizing.journal` with the playbook that
   opened it (entry strategy, else the frozen decision snapshot, else the run strategy), the entry quote's mid, and the lowest low and highest
   high of the regular-session one-minute bars while it was open. Shares only; holds longer than 30 hours get no excursions. It runs from the
   existing standing checkpoint thread at most once a minute, reads positions closed in the last 14 days through the `(run, closed_at)` index,
   and writes only closed rows. Never in the Tier-1 path.
2. **Report cards (Python computes every number)**: per run and per session, R multiples, excursions against and for in dollars and R, the
   share of the best move kept, entry slippage against the mid and cost drag (a lower bound: paper charges no fees), win rate, profit factor,
   expectancy in R, best and worst, average hold, longest losing streak, realized drawdown, compounded return against SPY from the finalized
   day rows, and breakdowns by playbook, ticker, entry hour (ET), exit reason and instrument.
3. **Performance page (paper environment, read-only)**: every run of the profile with its card, the run's tiles, a cumulative return vs SPY
   curve (or a realized P&L curve before the first finished session), the daily record with the AI review, breakdowns, a sortable trade table
   with a chart replay of any closed trade on Bullward's engine (entry, stop, target, exit, held-period zones, buy and exit markers), why
   entries were skipped (reasons grouped without their numbers) and problems (rejected orders, stuck positions) per session, paper vs
   backtest drift once a playbook has five paper trades on one ticker, and a two-run comparison. Linked from the Automation desk.
4. **Automatic digest for development**: after every run of a session has its final day row, write `<session>.md`, `<session>.json` and
   `latest.md` in `backend/data/performance-reports/` (git-ignored, local only, atomic replace), rewritten when a review arrives later.
   Future agent sessions read `latest.md` before changing strategy, exit or sizing logic.
5. **AI daily review (Tier 2, owner decision of December 20: OpenAI writes reviews and lessons, DeepSeek a short UI summary)**: minutes
   after a day is final, at most three days per pass, through `ai_router` tasks `performance_review` (OpenAI, no fallback) and
   `performance_summary` (DeepSeek, no fallback), under the daily spend cap. The model receives rates, R values, percentages, tickers,
   playbook names, entry hours, holds and exit reasons only: no amount, quantity, price, account, portfolio name or id. Sentences that state
   a figure the payload did not give, or any dollar amount, are dropped; experiments must name a registered playbook. Stored on the day row;
   it changes no setting and reaches no order. Days without closed trades (and without a loss-limit hit) make no call. Failures retry after
   an hour, three times at most.
6. **Read routes**: `GET /api/performance/runs?profile=` (profile write guard, unknown profile 404), `GET /api/performance/runs/{run}`
   and its trade replay route (run write guard). The digest is a local file only; no route serves it.

## Prompt 95 review (same message, separate commit)

Codex (`gpt-6.2-sol`, high) reviewed Prompt 95 over five rounds. The fixes:
- chart move and cancel refuse a stale order version (`expected`);
- the chart's Close sells only the user's own shares, as the server counts them;
- schema v20 adds `paper_orders.keep_automation`, so the fill rechecks a Close in its own transaction;
- request-scoped tickets, fenced polls and cancelled gestures;
- the embedded-chart candle fix and a stronger SmokeTest assertion.

## Prompt 96 review fixes

Codex (`gpt-6.2-sol`, high) reviewed the first build read-only (3 high, 8 medium, 2 low findings). The fixes:
- the journal and digest run in their own lifespan worker, not inside the standing supervisor's checkpoint;
- schema v21 indexes day rows by session and portfolios by profile;
- the model sees fixed skip-reason labels and registered playbook, exit and ticker names only, never stored free text;
- results count filled units and initial risk, and only finished positions (all sales priced, not a reset) are scored;
- the DeepSeek headline has its own field allowlist, and both review tasks are locked to their owner-set providers;
- excursions use regular-session prints clipped to the hold, are retried when coverage is short, and are fenced by
  the close they measured;
- the detail route reads stored day metrics plus a light projection for today; runs and trades are paginated, and
  each day row shows its own trade stats (R, PF, hold, streak, drawdown);
- the figure filter checks sign and unit and drops money claims; review and headline are separate, independently
  retried stages; reviews wait for the close and leave half the daily spend cap to the order path;
- digests live in one folder per database, record a source revision, and `latest.md` follows the newest session only;
- replay uses a bounded, run-guarded candle route (shares only; options say why there is no replay);
- paper vs backtest matches the scorecard on family, ticker, horizon and interval;
- the page fences requests per selection, polls days awaiting review, and uses buttons for row actions.

A second Codex round (no high findings) led to these fixes:
- excursion windows store market data only, with exact millisecond bounds and nothing at or after the session close;
  the fills are added when a trade is read;
- a trade belongs to the New York calendar day of its close, in the page, the digest and the review;
- the digest revision covers the positions closed that day, each Markdown file carries a revision marker, and a
  session or `latest.md` whose files disagree is rewritten;
- the digest folder is named after the database's full file name;
- run summaries are cached for a minute, large runs are computed in the background pass, and trade pages use an
  indexed keyset cursor that returns only the next page;
- review writes are compare-and-set on a unique revision; each stage checks the window and today's settled plus
  reserved spend; a day still awaiting a sale price waits up to two days before it is skipped;
- the figure filter no longer lets an unsigned figure stand for a negative value and drops number words that were
  not given, exponents and multiplier words;
- the page keeps one copy of a trade that appears on two loaded pages.

A third Codex round (no high findings) led to these fixes:
- `ai_router.ask_json` gains an optional `spend_share`: the review tasks reserve spend only within half the daily
  cap; `committed_today` reads in one snapshot and each stage's check uses a fresh clock;
- one summary computation per run at a time, each on a new read snapshot, so an older card never replaces a newer
  one; large runs are drained four per pass and the page asks again until their cards are there;
- the digest revision hashes the digest's own content, so every input it shows is covered;
- a damaged digest marker reads as missing instead of stopping later passes;
- a review stored before revisions existed must match whole, and "no review yet" never matches one;
- on refresh, the page keeps the previous first page while older pages are loaded, so no trade drops out between
  pages.

A fourth Codex round (no high findings) led to these fixes:
- loaded trades live in one map by id; a copy from a later request wins, and while older pages are loaded or loading a
  refresh adds to the map instead of replacing it;
- the pending-card poll never overrides a newer explicit list load and only fills cards that are still missing;
- large runs are computed first come, first served, each leaving the queue once computed;
- list and detail take the card before opening their own read, so the trades shown are never older than the card.

A fifth Codex round (no high findings) led to these fixes:
- a refresh removes trades that are open again (a late fill) from the loaded closed trades, and an older reply cannot
  put them back;
- the list route accepts up to 50 run ids, so the page fills in pending cards wherever those runs now sit.

A sixth round found one more ordering case, fixed: the open positions of the detail on screen always win, so a trade
is never shown both open and closed.

## Rules that apply

- `AGENTS.md`: Tier-2 work out of band and never between a decision and an order; Python computes numbers and models never recompute them;
  model output is untrusted data; no personal data to model providers; daily spend cap and safe fallback; no paid calls in tests;
  account guards on routes; no O(N) full-history scans in request handlers; schema changes in centralized migrations, with the live database
  backed up before code with a schema bump first runs against it; cross-model review before merging to `main`.
