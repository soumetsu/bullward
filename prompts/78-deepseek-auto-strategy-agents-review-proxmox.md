# Prompt 78 — DeepSeek build, chat agent on DeepSeek, AI-selected strategies, AGENTS.md review, Proxmox notes

Date: December 18, 2026

Owner prompt (`/orchestration`):

> Start the deepseek build. Replace the Chat agent feature's api from Gemini, to DeepSeek.
>
> Next, review the current AGENTS.md and any rules. Which ones are most crucial, ones that would be beneficial but arent included, and ones that are holding things back? Such as the "make python check things first only, constantly" (IF its bad).
>
> Additionally, with the deepseek build and automated trading, i dont want to just have "OpenAI + SMA". The front end displays that, and im not sure if the backend displays that. Get rid of the dropdown menu for the choices between that, and let the "recommended" settings show which one, as well as have an AI layer do a check for each one, and pick which one is the best one(s).
>
> Create a new folder/file called "Proxmox", where there will be notes/MD files on preferences and transferring to proxmox home lab. I've decided to not use cloud at all. For personal usage, I will use tailscale the majority of the time. I am aware of domains, and know how to buy them (most likely will not do yet).

## Coordinator plan

| Task | Owner | Scope |
| --- | --- | --- |
| D. DeepSeek provider layer and chat agent | Claude Opus 5.5 high worker (child worktree) | `backend/ai_router.py` (DeepSeek + OpenAI, per-task routing, JSON validation, daily spend cap, circuit breaker, fallback); scanner pre-screen and news relevance on DeepSeek; chat agent text on DeepSeek with OpenAI fallback; provider settings UI |
| E. AI-selected strategies | Claude Opus 5.5 high worker (child worktree) | remove the Strategy dropdown and "OpenAI + SMA"; deterministic scorecards + DeepSeek per-strategy checks + OpenAI final pick write the active strategy set per ticker (Tier 2); Tier-1 engine reads it; AI trade review works for any selected strategy; Recommendations panel shows the choice |
| F. AGENTS.md review | Coordinator | crucial / missing / holding-back rules, report to owner |
| G. `Proxmox/` notes | Coordinator | preferences (no cloud, Tailscale, domain later) and the migration plan |
| Review | Codex (gpt-5.6-sol high) once its limit resets ~01:49 ET | read-only adversarial review of D and E before merge |
| Later | after D merges | watchlist-wide DeepSeek rapid scanner (proposed in Prompt 77) |

Owner decisions recorded in `docs/user_preferences.md` (Dec 18).
