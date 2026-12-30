# Prompt 97: Automation visibility and Confirm all

## Owner request (December 29, 2026)

> Add a better indicator in the dropdown menu to show that automation is enabled.
> For here, show the automation on the dashboard and its performance as well (if not stated).

> proceed with the suggested changes, with additional changes: Have an option to confirm all, and a short summary.

The second message pointed at Paper Trade automation, Selected strategies, where several tickers had been confirmed one at a time.

## Scope agreed in chat

1. **Portfolio switcher**: the native `<select>` can only show text, so automated portfolios get a leading state prefix
   (`▶ AUTO RUNNING`, `◷ AUTO · WAITING FOR OPEN`, `❚❚ AUTO PAUSED`) and sit in an "Automation on" option group above "No automation".
   With nothing automated the list stays one ungrouped list. The closed switcher face shows a stronger pill (`AUTO · Running`,
   `AUTO · Waits for open`, `AUTO · Paused`), coloured per state, with a pulse for running that respects reduced motion.
2. **Dashboard "Paper automation" panel** (paper dashboard, above Markets): one row per running, waiting or paused run with strategy (links to
   that run on the Performance page), portfolio, status, today's realized trades and net P&L, net since start, trades, win rate,
   expectancy and return vs SPY, plus the latest AI review headline when one exists. It reads `GET /api/performance/runs` (the Prompt 96 report
   cards) on open and once a minute while the page is visible. Python computes every number; `run_list` adds `today` (ET session from the
   card's day rows) and `headline` (newest final day with an ok review).
3. **Selected strategies**: a short summary (tickers by state, who picked them, horizon, strategy families, latest pick) and, on a live and
   unpaused run with watch-only tickers, a "Confirm all (N)…" button. It lists each proposal in one confirmation dialog, then confirms them one
   by one through the existing per-ticker endpoint, so the server's evidence-revision and current-proposal checks still apply; any refusal is
   reported by ticker and nothing else changes. No new backend order or trading surface.

## Review fixes (Codex round 1, "merge after fixes")

- A confirmation now carries the horizon, timeframe and strategy settings the owner reviewed; the server refuses it when the
  ticker no longer waits for confirmation or the proposal changed (another variant of the same family, horizon or timeframe).
  The dialogs show the variant, horizon and timeframe.
- `GET /api/performance/runs?active=true` lists every run that is not stopped, so newer stopped runs cannot hide an active one.
- Confirm all keeps its result on the run it was for, stops if the owner moves to another run, fences out older polls, and
  tells an explicit refusal apart from a lost response (checked against the refreshed run).
- The Dashboard panel aborts on profile change and unmount, keeps rows with a stale note after a failed refresh, refreshes when
  the tab becomes visible, shows $0 for no closes and labels sampled cards; the headline survives a newer skipped review; the
  summary says ready or selected outside a live run and counts a replaced proposal's latest check; dark group pill contrast.

## Review fixes (Codex round 2, "merge after fixes")

- The confirmation now carries a server-issued `proposal_key` (ticker, horizon, timeframe and the whole proposed member:
  variant, entry rule, exit profile, evidence policy and verdict), stable across unchanged routine checks; the dialogs name
  the tested interval, entry rule and exits.
- The active run list returns the whole active set; a lost response settles only when the same variant shows as owner
  confirmed; an older poll's failure cannot overwrite confirmation feedback, which has its own status lines; the Dashboard's
  stale note no longer hides the retained rows; the summary shows when strategies were last checked.

## Review fixes (Codex round 3, "merge after fixes")

- A confirmation is refused when the proposal was checked before the run's latest settings change or resume, so consent is
  bound to the run settings in force; the confirmed member keeps the approved key as a receipt, and a lost response settles
  only against that receipt; the dialogs say a run's own exits take precedence over the scorecard's.

## Review fixes (Codex round 4, "merge after fixes")

- The confirmation key also binds the run context (settings version, last settings change or resume, portfolio risk level),
  so any settings edit or risk change needs fresh consent even when the proposal looks the same; a proposal checked in the
  same second as a settings change counts as checked before it.

## Review fixes (Codex round 5, "merge after fixes")

- The key also binds the run id, the server's overnight-hold switches and the ticker's latest scanner admission, and the
  confirmation checks inside its transaction that the ticker is still in the run.

## Review fix (Codex round 6, owner: "Fix the issue first only.")

- Each scanner-managed ticker keeps an admission generation (`streaks_json._admitted`, apart from the 24-entry change log),
  carried through every scan pass and a scanner opt-out and opt-in, ended on removal and new on readmission; the
  confirmation key binds to it, so unrelated scanner history never moves a key and consent never carries across a
  removal and readmission.

## Out of scope

- Any change to strategy, exit, sizing or gate logic.
- Live (real-money) automation; the LIVE locks stay off.
