# Current project state

Updated: 2026-12-18 (about 02:10 ET)

## Where things stand

Branch `main`: Prompt 77 fixes (systemd-scope launcher, passwordless sign-in note) and the Prompt 78 coordinator work (AGENTS.md rules, `Proxmox/` notes, docs) committed on owner approval, not pushed. Worker results D and E are not merged yet. Untracked and left alone: `prompts/BIG.md`, `.vite/`. Schwab refresh token valid until about 2026-12-23 14:02 ET.

**Services:** `python3 -m scripts.services start|status|restart|stop`. Prompt 79 (uncommitted): on Linux each server is a transient systemd user service (`bullward-backend-8001.service`, `bullward-frontend-5175.service`, `Restart=on-failure`), parented by systemd, not Orca. The earlier scope fix failed because `orca-provider-exec` is a child subreaper that kills orphaned chat descendants; the app was down 23:12–01:56 ET. Restarted 01:56 ET; crash restart verified.

**Database:** live DB at schema v9 (no credentials; the owner's "1st Portfolio" profile is passwordless). Backup before v9: `.bullward-local/backups/market-observations.pre-p76-v8.sqlite3`. Prompt 78 adds v10 (D) and v11 (E, renumbered at merge): back up again before restarting on merged code.

## Prompt 78 (`prompts/78-deepseek-auto-strategy-agents-review-proxmox.md`), Orca run `run_f665cb0f3b56`

| Task | Who | Status |
| --- | --- | --- |
| D. DeepSeek router (`backend/ai_router.py`, per-task routing, cap, breaker, fallback), scanner + news on DeepSeek, Chat agent typed chat on DeepSeek, AI providers panel | Claude Opus 5.5 high, worktree `p78-deepseek` (dispatch `ctx_675ec80fbaee`) | done ~00:45 ET: v10 tables `ai_provider_settings`/`ai_usage_daily`, pytest 1168 passed, node 306, build OK, SmokeTest exit 0; voice removed from Chat agent (Gemini code kept). Coordinator review fixes done (dispatch `ctx_332ca126e424`): scanner outage no longer blocks exit-only signals; DeepSeek data disclosure line. Next: Codex review (spec `.bullward-local/specs/p78-review-D.md`). |
| E. AI-selected strategies: no dropdown or "OpenAI + SMA"; DeepSeek checks each strategy, OpenAI picks 1–3 per ticker (Tier 2), engine reads it; AI trade review over any strategy; Recommended shows it | Claude Opus 5.5 high, worktree `p78-auto-strategy` (dispatch `ctx_42d4543d3bc8`) | done ~01:00 ET: `backend/strategy_selection.py`, `selection_routes.py`, v10 (renumber to v11) `strategy_selections` + ALTERs; pytest 1173 passed, node 152, build OK, SmokeTest exit 0, light/dark desktop+portrait checked. Coordinator read selection + `auto_decision`; open question for review: first candle of a run treats an existing +1 state as an up edge (legacy combined behaviour) |
| F. AGENTS.md review | coordinator | applied in full on owner approval (real-money checklist marked temporary) |
| G. `Proxmox/` notes (no cloud, Tailscale, domain later) | coordinator | written |
| Review | Codex **gpt-6.2-sol** high (owner: never 5.6-sol), read-only | the 5.6-sol reviews were stopped (usage limit, wrong model); start new ones when D2 and E2 report, with specs `.bullward-local/specs/p78-review-{D,E}.md` (scope extended for D2/E2) |
| Later | after D merges | watchlist-wide DeepSeek rapid scanner |
| P79 E2. Pause + resume feasibility check (+ downtime check) | E worker, follow-up `ctx_2abc47febffb` | running |
| P79 D2. Chat agent + Ask about chart UX | D worker, follow-up `ctx_9ff0ee43f656` | running |
| P79 F. Compare vs S&P 500/indexes + small UX | Claude Opus 5.5 medium, worktree `p79-compare-ux` (`ctx_7cbafb2c6915`) | running |

Specs: `.bullward-local/specs/p78-{D-deepseek,E-auto-strategy}.md`. Workers write verification drafts to `.bullward-local/specs/p78-{D,E}-verification.md`.

## Open items and owner decisions

- **Reminder until built: spoken alerts.** Owner wants a voice setting that reads alerts and events aloud like advanced brokerages (open-ended, fit Bullward). Details in `docs/open-ideas.md`; the Gemini voice code stays for it.
- Next: when D and E report, have Codex (gpt-5.6-sol high) review both read-only, merge D first, renumber E's migration to v11, back up the live DB, full gate, restart services, live DeepSeek health check.
- Not verified: real multi-tab sign-in/out sync, pop-outs with the new switcher, Webull-paper rows in All portfolios with a live snapshot, Windows launcher detachment.
- Accounts are local-only (GET routes not session-protected, no password reset, plain HTTP); see `Proxmox/` for the homelab plan.

Older milestones are in `handoffs/archive.md` and `git log`.
