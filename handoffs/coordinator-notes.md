# Standing notes for the coordinator (any model)

These rules came from the owner in chat. They were kept in the Claude coordinator's private memory, which other models cannot read. `AGENTS.md` and `docs/user_preferences.md` still take precedence. Update this file when the owner changes a rule.

## Orca orchestration

- CLI: `orca` (on Linux the shim is at `~/.config/orca/linux-orca-cli-shim/orca`). Commands sit under `orca orchestration …`; `orca orchestration --help` lists them.
- Resume the run: `orca orchestration run-use run_f665cb0f3b56`. Then use `worker-list --environment local --run <run>`, `inbox --run <run>` and `check`.
- Start a worker:
  - `worker-start --run <run> --agent codex|antigravity|claude --model <id> --effort <level> --worktree path:<dir> --spec-file <spec>`;
  - use `--retry-of <dispatch>` for a follow-up on the same task.
- Message a worker: `send --to dispatch:<id> --delivery queue --subject … --body-file -`.
- Clean up: `worker-release --dispatch <id>` once a worker has settled; `worker-stop --dispatch <id>` to stop one.
- Orca resumes workers by itself after a usage limit, so do not poll. One writer per worktree. Workers never commit.
- Git's stash list is shared by every worktree. Use exact stash refs only; never a bare `git stash pop`, `apply` or `drop`.

## Which model for which worker

- **Codex:**
  - never `gpt-5.6-sol`;
  - default `gpt-6.2-sol`, with `gpt-6.1-sol` allowed for lighter tasks;
  - always pass `--model`;
  - Fast mode (priority tier) stays off.
- **Trading logic and reviews:** the strongest model at high effort.
- **UI-only work:** `--effort medium`, with a spec that lists exactly which files to read and puts the API contract inline.
- **Cross-family review before merge:** the reviewer comes from a different family than the writer (Claude, Codex or Gemini).
- **Antigravity (`agy`):**
  - It runs Gemini 4 Neon/Carbon/Hydrogen and Claude Opus/Sonnet 5.5, with no GPT models. Check quotas with `agy usage`.
  - The Claude quota is tiny: about two Opus-high tasks a week, one worker at a time.
  - Gemini (`--model gemini-4-neon-high`) is cheap, about 2% of the weekly quota for a full review, and serves as the third review family.
- **Claude Fable 5.2 needs paid credits.** Do not use it without the owner's say-so.

## Working rhythm

- Run targeted tests while working, and one full gate per goal before a commit (full pytest, node tests, Vite build, SmokeTest when the UI changes). Workers do the same.
- Automated-trading edits are allowed when they are major improvements. They still follow the AGENTS.md invariants and need the owner's review before any commit.

## Product facts

- **Product model calls:** move a task to another provider only on the owner's direction, through `backend/ai_router.py`. Changing worker models never rewires product calls.
- **Massive API:** used for news only (news checks and news inputs to automation). Price history, backtests and scorecards read Schwab. Do not add Massive price calls.
- **Trading UI style:** a professional brokerage terminal:
  - dense tables, right-aligned tabular numbers, hairline borders, one restrained accent;
  - no gradients, glow, emoji or decorative cards; system fonts;
  - keep the black dark mode, green Buy and red Sell, and the SmokeTest `data-testid` hooks.
- **Webull "accessed using the OpenAPI" notices** come from this app's own key use. If the owner mentions one, ask whether they approved it and whether something touched Webull at that time. Never run `scripts/verify_webull.py` or live Webull token calls from workers.
