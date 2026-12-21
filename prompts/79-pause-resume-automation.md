# Prompt 79 E2 · Pause and resume paper automation

> For the automation, let "stop" automation have a "pause" automation. Upon reload, for the portfolio of an account, it can pick up on the same strategy, (but first it will detect the amount of time elapsed, and see if its still feasible).

- Pause persists by portfolio and stops new entries, queued entry orders and model activity. Keep the selected strategies and per-strategy states, and continue deterministic exits.
- Show the saved strategy set, pause time, elapsed time and a deterministic feasibility check when the desk reattaches. Offer an explicit resume, a fresh start with saved settings, or a stop.
- Check time and horizon, market calendar, options expiry and flatten cutoffs, scorecards and AI selection age, open positions, quote and bar coverage, portfolio risk and venue. Make the maximum pause age configurable.
- Resume after an owner confirmation and backend recheck. Re-seed from completed bars without replaying missed signals. Record pause and resume history. Apply the same checks on startup after downtime.
- Extend the strategy-selection migration and verify with focused backend tests, the full gate and the browser pause/reload/resume flow.
