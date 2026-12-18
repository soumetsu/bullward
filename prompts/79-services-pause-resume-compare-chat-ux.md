# Prompt 79 — Services down again, pause/resume automation, index comparison, chat and Ask chart UX

Date: December 18, 2026

Owner prompt:

> Codex has reset.
> Im still seeing the front end issue. Do a deeper check, and see how to fix it, including restarting a different service/replacing one (if feasible).
>
> For the automation, let "stop" automation have a "pause" automation. Upon reload, for the portfolio of an account, it can pick up on the same strategy, (but first it will detect the amount of time elapsed, and see if its still feasible).
>
> Add small but usable/relevant features to the live chart page/dashboard page or other, (nothing major, but something to enhance the user experience. One should be the ability to compare portfolios (or tickers) to the S&P 500/other indexes. Improve the user experience/features of the AI chat feature as well, as well as the "ASK CHART" feature.

## Coordinator plan

| Task | Owner | Scope |
| --- | --- | --- |
| Services | Coordinator | Root cause: Orca's `orca-provider-exec` is a child subreaper that adopts and kills orphaned chat descendants regardless of session or cgroup, so the Prompt 77 scope fix could not work. `scripts/services.py` now runs each server as a transient systemd user service (parent: the systemd user manager) with `Restart=on-failure`. |
| E2. Pause and resume | Claude Opus 5.5 high (worktree `p78-auto-strategy`, follow-up to E) | Pause keeps exits running and blocks entries; resume card with a deterministic feasibility check (elapsed time, session, expiries, selection age, positions, data, risk); the same check on engine start after downtime |
| D2. Chat and Ask about chart UX | Claude Opus 5.5 high (worktree `p78-deepseek`, follow-up to D) | cancel/retry/copy, safe Markdown, context chips, history, progress steps, result card, Discuss in chat |
| F. Index comparison and small UX features | Claude Opus 5.5 medium (worktree `p79-compare-ux`) | ticker and portfolio comparison against SPY/QQQ/DIA/IWM, plus 3–5 small Live chart and Dashboard improvements |
| Review | Codex gpt-5.6-sol high | the D and E reviews hit Codex's usage limit at about 01:55 ET; Orca continues them at 06:51 ET with the added scope |
