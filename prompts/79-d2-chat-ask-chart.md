Follow-up task in your worktree (p78-deepseek): improve the Chat agent and "Ask about chart" user experience

Owner request (verbatim): "Improve the user experience/features of the AI chat feature as well, as well as the "ASK CHART" feature."

Keep your Task D work, and build on it in the same worktree, uncommitted. A Codex review of your Task D diff is paused by a usage limit until about 06:51 ET, and it will then review the whole worktree, including this. Other workers own the automation desk and engine (E: `paper_automation.py`, `decisions.py`, `AutomationDesk.vue`, `Recommendations.vue`) and the dashboard and live chart features (F: `Overview.vue`, `CandleChart.vue`, `MarketTrend.vue`, new compare components). Do not edit those files.
- In `App.vue`, keep hunks small and limited to the chat panel and the "Ask about chart" button wiring.
- Backend changes stay in `chart_agent.py`, `ai_router.py`, `assistant_data.py` and chat-related code. Do not change `decisions.py`; read what it already returns.

## Scope

Pick a coherent set of small, genuinely useful improvements. Match the professional brokerage-terminal style in `docs/user_preferences.md`: technical, not playful.

**Chat agent** (`ChartAgentChat.vue`). Candidates:
- a visible request state, with elapsed time and a Cancel button (abort the fetch);
- Retry on error;
- Copy answer;
- Enter to send, Shift+Enter for a newline, Esc to close, and a shortcut to focus the input;
- a draft that survives reloads;
- safe Markdown rendering of answers (bold, lists, code, tables). Escape everything, and never `v-html` raw model text without a sanitizing renderer you write and test;
- ticker mentions that open the chart;
- context chips showing what the chat can see (ticker, portfolio, chart attached or not, provider) and letting the owner change them;
- follow-up suggestions based on the current context, for example held positions or the last assessment;
- a better history panel: search, rename, delete, and grouping by ticker or day;
- per-answer provider, model, fallback flag and estimated cost from the router;
- clearer messages for DeepSeek with no credits, the spend cap, or no key;
- a tidy tool-results display.

**"Ask about chart"** (the button in the live chart toolbar → `ChartDecision.vue` / `ChartAssessment.vue` / `chartCapture.js` / `FrozenChartCapture.vue`). Candidates:
- clear progress steps (capturing chart → analyst → reviewer → done) with timing;
- a compact result card: proposal, probability, main evidence, the reviewer's verdict, the authorizing strategy if the facts carry one, and freshness;
- a reason shown whenever the button is disabled (no completed candle, replay, already running, no key);
- "Ask again" and comparison with the previous assessment for this ticker;
- a short history of recent assessments for the ticker;
- "Discuss in chat", which sends the assessment into the Chat agent as context;
- copy summary;
- a keyboard shortcut.

Don't overbuild. Pick roughly the 8–12 items with the best value for effort, and list what you skipped and why.

## Rules

- No new dependencies. No new paid model calls unless the owner triggers them. Keep every existing safety property: chat never places orders, and `/risk` commands stay exact-match.
- Tests:
  - node tests for any new helpers (the Markdown renderer must have XSS tests: script tags, `javascript:` links, attribute injection);
  - pytest for backend changes;
  - SmokeTest updates for the chat and Ask flows.
- Run targeted tests while you work and one full gate at the end: full pytest, all node tests, the Vite build and the SmokeTest. Check both features in a real browser, in light and dark mode, at desktop and portrait widths. Save 2–4 screenshots under `docs/screenshots/` if they help review, with no personal data. Stop every process you start.
- Append a dated `## 2026-12-18 — Prompt 79 D2: chat and Ask about chart UX` section to `/home/henry/orca/bullward/.bullward-local/specs/p78-D-verification.md`. Update `docs/feature-inventory.md` and `docs/design-pipeline.md` in place. Report with `worker_done`: the features built, what was skipped, the files, and test results.
