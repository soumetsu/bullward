# Prompt 86 · Pre-Implementation Integration and Repository Cleanup

December 21, 2026.

## Objective

Bring all completed, intended, and approved Bullward development work together into a stable, verified, committed, and pushed `main` branch before beginning the next automated trading development session (`autotrade_backend.md`).

- Use a single implementation agent (no orchestration or additional agents).
- Do NOT begin implementing `autotrade_backend.md`; preserve it for the next development session and include it in the proposed commit.
- Audit all local branches, worktrees, uncommitted/untracked files, stashes, remote divergence, running services, and active databases without assuming handoffs are current.
- Preserve all existing user work: do not discard changes, delete branches, remove worktrees, or rewrite Git history.
- Investigate and resolve confirmed integration blockers—particularly Gemini Finding #3 (stale Webull/option exit dispatch references after partial sales, scale-outs, closes/reopens, and crashes), partial-fill state consistency, automation persistence/restart behavior, and compatibility between newer `main` changes (Prompts 84–85) and `soumetsu/p83-integration`.
- Assess `soumetsu/p79-compare-ux` and defer incomplete/unreviewed work rather than expanding into general feature development.
- Validate the v9 -> v13 SQLite migration against isolated read-only copies of both active databases without migrating live databases or restarting running services without explicit approval.
- Run the full verification suite (pytest, Node tests, Vite build, isolated workstation/Demo/standing SmokeTests, DB migration preservation, and Git/artifact hygiene checks) and record actual results in `docs/verification.md`.
- Update `handoffs/current.md`, `handoffs/unfinished.md`, and `docs/design-pipeline.md` where needed without modifying `docs/user_preferences.md`.
- Stop at an independent review and approval checkpoint before committing, merging into `main`, or pushing, and provide a concise read-only cross-model review prompt for a separate Codex session.
