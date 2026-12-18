# Running Multiple Models Together: Antigravity (Gemini) + OpenAI (Codex) in Orca IDE

This guide explains how to coordinate **Antigravity (Google Gemini models)** and **OpenAI (Codex)** simultaneously in **Orca IDE** so different models work on different parts of Bullward in parallel without merge conflicts.

---

## 1. The Three Multi-Model Patterns Available in Your Setup

You have **three distinct layers** of multi-agent / multi-model execution inside Orca IDE right now:

| Layer | Models Used | How It Isolates Work | Best Use Case |
|---|---|---|---|
| **A. Orca Cross-Agent Orchestration** (`/orchestration` or `orca` CLI) | **Antigravity (Gemini)** + **OpenAI (Codex)** side-by-side | Spawns each worker in its own **isolated Git child worktree** (`--worktree new-child`) or existing worktree | True **cross-provider** collaboration: e.g., Gemini builds Vue UI + architecture while OpenAI Codex builds Python OMS/backtester, or Codex adversarially reviews Gemini's diff (and vice versa). |
| **B. Independent Orca Worktree Handoffs** (`orca worktree create` or Orca Sidebar) | Any mix of **Antigravity** tabs and **Codex** tabs | Top-level or child Git worktrees (`main`, `feat/engine`, `feat/schwab`, `feat/ui`) | Working interactively in two tabs at once—one chat running Gemini, another chat running OpenAI Codex on a separate feature branch. |
| **C. Antigravity Internal Subagents & Workflows** (`invoke_subagent`, `run_workflow`, `/teamwork`) | **Gemini Pro** + **Gemini Flash** + **Gemini Flash-Lite** | Isolated subagent contexts (`Workspace: "inherit"`, `"share"`, or `"branch"`) | Fast parallel research fan-outs across 20+ files (`Flash`), deep quant/architecture sub-tasks (`Pro`), or staged Python `run_workflow` pipelines inside a single Antigravity chat. |

---

## 2. Recommended Role Split: Antigravity (Gemini) vs. OpenAI (Codex)

Because Bullward was originally built in Codex Desktop and now lives in Orca IDE where both **Antigravity** and **Codex** are signed in, pairing them removes single-model blind spots:

- **Give Antigravity (Gemini High / Pro) ownership of:**
  - Coordinator / Architect planning (`/plan`, `/grill-me`, `/orchestration`).
  - Full-stack Vue 3 + TradingView Lightweight Charts UI, interactive inline Orca HTML visuals, and `Gemini Live` voice/multimodal integration.
  - Multi-file codebase exploration (`research` subagents and `run_workflow` parallel audits).
- **Give OpenAI (Codex) ownership of:**
  - Pure backend Python modules: SQLite WAL migrations, `TradingEngine` event loop, Webull MQTT/gRPC & Charles Schwab OAuth/WebSocket adapters, and decimal OMS accounting.
  - Quantitative backtester math (`backtest.py`, slippage/spread simulation, pytest edge-case suites).
  - **Adversarial Cross-Model Code Review:** Having Codex audit code written by Gemini (and Gemini audit code written by Codex) catches subtle bugs—like banker's rounding, lock contention, or timestamp skew—far better than having a model review its own code.

---

## 3. Exact Prompts & Commands You Can Use in Orca IDE

### Workflow 1: Supervised Parallel Split From Your Main Chat (Simplest!)
From an Antigravity (or Codex) chat on `main`, just invoke `/orchestration` in plain English. Because Orca wires the `orchestration` skill automatically, you can type:

```text
/orchestration Split this into two parallel child worktrees and supervise both:
1. Spawn a Codex worker in child worktree `engine-sqlite-wal` to replace hardcoded 2026 in backend/timeframes.py with exchange_calendars and consolidate all SQLite DDL into one WAL startup migration with unit tests.
2. Spawn an Antigravity worker in child worktree `ui-router-cleanup` to refactor frontend/src/App.vue and status telemetry without touching backend/*.py.
Wait for both workers to report back, cross-check their diffs and tests, and summarize before merging.
```

**What happens under the hood:**
1. Your coordinator chat runs `orca orchestration worker-start --environment local --worktree new-child --name engine-sqlite-wal --agent codex --spec-file ...` and `--agent antigravity` in parallel.
2. Because each worker gets its **own Git child worktree** and **disjoint file ownership** (`backend/` vs `frontend/`), neither overwrites the other's edits.
3. Orca automatically wakes your coordinator chat when each worker calls `worker_done`, so the coordinator can verify tests and merge both child branches cleanly into `main`.

---

### Workflow 2: Cross-Model "Author + Adversarial Reviewer" Loop
Whenever you finish a high-stakes trading module (like Webull/Schwab order routing or 0DTE liquidity gates), ask your active Gemini chat:

```text
Have an Orca Codex worker do a strict read-only adversarial review of our uncommitted diff in this worktree—checking for race conditions, spread/rounding bugs, and failure modes—and report back. Make no edits until we review its findings.
```

Your Antigravity agent will dispatch `--agent codex --worktree current` in read-only mode, receive Codex's critique automatically, and synthesize the fixes for your approval.

---

### Workflow 3: Fire-and-Forget Parallel Feature Branches ("Handoff")
When you want to spin up an OpenAI Codex session (even pinned to a specific OpenAI model & reasoning effort) in a separate Orca tab that you can chat with directly while keeping your current Gemini chat free:

Ask in chat:
```text
Hand off building the standalone Charles Schwab OAuth + OPRA option-chain client (`backend/schwab.py` + `scripts/check_schwab.py`) to a new top-level Codex worktree named `feat-schwab-api`.
```
*(Or via Orca CLI directly:)*
```bash
orca worktree create \
  --name feat-schwab-api \
  --no-parent \
  --agent codex \
  --prompt "Read training/AGENTS.md and training/ISSUES_AND_SOLUTIONS.md. Implement an isolated read-only Schwab OPRA option chain adapter with unit tests. Do not commit until reviewed." \
  --json
```
To pin a specific model or reasoning effort on a new worker/handoff, add `--model <provider-model-id> --effort high`.

---

### Workflow 4: Antigravity Multi-Tier Subagents & Python Workflows (Inside One Chat)
Even without spawning external Orca worktrees, your Antigravity agent can run multiple Gemini model tiers concurrently:
- **Fast Parallel Research (`flash` / `pro` subagents):** Ask *"Spawn 3 parallel research subagents to audit `backend/venues.py`, `backend/paper.py`, and `backend/decisions.py`"* — Antigravity invokes `invoke_subagent` concurrently and aggregates their reports without bloating your main chat context.
- **Code-Driven Pipelines (`run_workflow`):** For large batch jobs (e.g., auditing all 35 backend files against the new `training/AGENTS.md` checklist), ask *"Use `run_workflow` to fan out `flash` reviewers across every file in `backend/` in parallel, then pass flagged bugs to a `pro` synthesizer."*
- **Autonomous Team Board (`/teamwork`):** Type `/teamwork` when tackling a multi-module milestone where you want specialized workers (Architect, Backend Engineer, Quant Tester, UI Engineer) coordinating over a shared board.

---

## 4. Golden Rules to Avoid Multi-Agent Conflicts

1. **One Writer Per Worktree:** Never let two edit-capable agents modify `--worktree current` at the same time. Readers/reviewers can share `current`; writers should always get `--worktree new-child --name <feature>`.
2. **Shard by Module Boundary:** When running parallel child worktrees, define crisp file boundaries in each worker's brief (e.g., Worker 1 owns `backend/webull.py` + `backend/live_feed.py`; Worker 2 owns `backend/backtest.py`; Worker 3 owns `frontend/src/components/`). Avoid having two branches edit the same god-file (`main.py` or `App.vue`) simultaneously—extract clean router/module files first!
3. **Point Every Worker at `training/AGENTS.md`:** Once you promote `training/AGENTS.md` to root `AGENTS.md` on `main`, **both Antigravity and OpenAI Codex automatically load `AGENTS.md` on startup**—giving every model across every worktree the exact same architectural rules!
