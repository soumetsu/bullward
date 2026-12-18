# Current project state

Updated: 2026-12-18 (about 00:50 ET)

## Where things stand

Branch `main`: Prompt 77 fixes (systemd-scope launcher, passwordless sign-in note) and the Prompt 78 coordinator work (AGENTS.md rules, `Proxmox/` notes, docs) committed on owner approval, not pushed. Worker results D and E are not merged yet. Untracked and left alone: `prompts/BIG.md`, `.vite/`. Schwab refresh token valid until about 2026-12-23 14:02 ET.

**Services:** `python3 -m scripts.services start|status|restart|stop`. On Linux each server runs in its own systemd user scope, so they survive Orca chat restarts. Running since ~22:40 ET Dec 17.

**Database:** live DB at schema v9 (no credentials; the owner's "1st Portfolio" profile is passwordless). Backup before v9: `.bullward-local/backups/market-observations.pre-p76-v8.sqlite3`. Prompt 78 adds v10 (D) and v11 (E, renumbered at merge): back up again before restarting on merged code.

## Prompt 78 (`prompts/78-deepseek-auto-strategy-agents-review-proxmox.md`), Orca run `run_f665cb0f3b56`

| Task | Who | Status |
| --- | --- | --- |
| D. DeepSeek router (`backend/ai_router.py`, per-task routing, cap, breaker, fallback), scanner + news on DeepSeek, Chat agent typed chat on DeepSeek, AI providers panel | Claude Opus 5.5 high, worktree `p78-deepseek` (dispatch `ctx_675ec80fbaee`) | running (resumed after a Claude usage limit at 00:30 ET); owner voice decision sent: remove voice from the Chat agent, keep the Gemini voice code |
| E. AI-selected strategies: no dropdown or "OpenAI + SMA"; DeepSeek checks each strategy, OpenAI picks 1–3 per ticker (Tier 2), engine reads it; AI trade review over any strategy; Recommended shows it | Claude Opus 5.5 high, worktree `p78-auto-strategy` (dispatch `ctx_42d4543d3bc8`) | design approved ~00:45 ET with changes (worker confirmed: today's AI reduce/close needs a down crossover, so skipping review on edge-free candles changes no orders); unmanaged shares sell only on the primary strategy's down edge; no pyramiding; refresh action for untested tickers; paid preview only on button press; routes in their own router; migration renumbered to v11 at merge |
| F. AGENTS.md review | coordinator | applied in full on owner approval (real-money checklist marked temporary) |
| G. `Proxmox/` notes (no cloud, Tailscale, domain later) | coordinator | written |
| Review | Codex gpt-5.6-sol high after its limit resets (~01:49 ET) | queued: read-only adversarial review of D and E |
| Later | after D merges | watchlist-wide DeepSeek rapid scanner |

Specs: `.bullward-local/specs/p78-{D-deepseek,E-auto-strategy}.md`. Workers write verification drafts to `.bullward-local/specs/p78-{D,E}-verification.md`.

## Open items and owner decisions

- **Reminder until built: spoken alerts.** Owner wants a voice setting that reads alerts and events aloud like advanced brokerages (open-ended, fit Bullward). Details in `docs/open-ideas.md`; the Gemini voice code stays for it.
- Next: when D and E report, have Codex (gpt-5.6-sol high) review both read-only, merge D first, renumber E's migration to v11, back up the live DB, full gate, restart services, live DeepSeek health check.
- Not verified: real multi-tab sign-in/out sync, pop-outs with the new switcher, Webull-paper rows in All portfolios with a live snapshot, Windows launcher detachment.
- Accounts are local-only (GET routes not session-protected, no password reset, plain HTTP); see `Proxmox/` for the homelab plan.

Older milestones are in `handoffs/archive.md` and `git log`.
