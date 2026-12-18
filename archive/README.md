# archive/

Stale, finished or superseded material kept for history. Nothing here is deleted, and nothing here describes current behavior.

## Rules for AI agents and models

- Do **not** read, search, cite or act on anything in this folder unless the owner explicitly names it (a file, folder or "the archive") in the current chat.
- Do not treat its contents as requirements, specs or decisions. Current truth lives in `AGENTS.md`, `docs/`, `handoffs/current.md` and the code.
- You may add material here: `git mv` it keeping its relative path (for example `archive/training/...`), then add a row to the index below. Never delete archived files unless the owner asks.
- A root `.ignore` lists `archive/`, so ripgrep-based tools (Claude Code, Codex, the owner's own `rg`) skip it by default. Trade-off: the owner must use `rg --no-ignore` (or open files directly) to search it. It stays tracked in Git; do not add it to `.gitignore`.

## Index

| Path | Archived | Reason |
|---|---|---|
| `training/ISSUES_AND_SOLUTIONS.md` | 2026-12-17 | Audit of Prompts 01-65 written against `28b72fe`. Most items are implemented or superseded; unbuilt items moved to `docs/open-ideas.md`. |
| `training/MULTI_MODEL_WORKFLOW.md` | 2026-12-17 | Orca multi-model playbook; the rules are already in root `AGENTS.md` and the orchestration skill. |
| `training/visuals/01-04*.html` | 2026-12-17 | Standalone illustrations of the audit (AAPL-era backtest, broker matrix, three-horizon specs); describe a pre-engine state. |

## Removed

| Path | Removed | Reason |
|---|---|---|
| `training/AGENTS.md` | 2026-12-17 | Owner asked to remove the outdated copy of the root `AGENTS.md` (the root file is the only agent instruction file). Recoverable from Git at `b26fc52`. |
