# Prompt 81 — DeepSeek go-live: review fixes, the watchlist quick scanner, and live checks

Date: December 18, 2026

Owner prompt:

> DeepSeek should have credits now. Implement full/the planned usage of DeepSeek now

The DeepSeek account showed $10.00 available (balance API, 12:15 ET).

## The planned DeepSeek usage

These plans come from Prompts 77 and 78 and `docs/user_preferences.md`:
- DeepSeek handles the cheap, frequent Tier-2 calls and rapid scanning.
- OpenAI keeps every decision that can lead to an order, plus the strategy recommender and the Analyzer.

| Use | Status before this prompt |
| --- | --- |
| Provider router (`backend/ai_router.py`): per-task routing, fallback, daily spend cap, breaker | Built in Prompt 78 D. The Codex review found 1 critical and 8 important defects. |
| Scanner pre-screen (`scanner_screen`) | Routed to DeepSeek (D) |
| News relevance check (`news_relevance`) | Routed to DeepSeek (D) |
| Chat agent (`chat_agent`) | Moved from Gemini to DeepSeek (D); the UI was improved in D2 |
| Strategy check before the OpenAI pick (`strategy_check`) | Built in Prompt 78 E (unmerged) |
| Watchlist-wide quick scanner | Planned for after D merged; not built |
| End-of-day automation review (`day_review`) | Planned in Prompt 80 |

## This prompt

1. **Fix every finding from the Codex review of D and D2.** The critical one: when the AI is unavailable or the cap is reached, a down crossover that opens a put is treated as an exit. Fix it before anything goes live.
2. **Make DeepSeek work live.**
   - Turn off thinking mode on the fast routes, following DeepSeek's documentation.
   - Load prices from DeepSeek's published table, including the peak and off-peak rates.
   - Record the spend from every completed request.
   - Reserve the spend cap atomically.
   - Keep provider-specific allowlists, so no identifiers are sent to DeepSeek.
3. **Build the watchlist quick scanner.**
   - It runs during the session in the backend.
   - Python computes the signals and statistics for the watchlist and the automation tickers.
   - DeepSeek ranks and labels the shortlist in batches.
   - If DeepSeek is unavailable, a deterministic Python ranking takes over; there is no OpenAI fallback, to keep costs down.
   - A Scanner panel shows the results, with "Open chart" and "Add to automation" actions. The scanner never starts or changes an automation.
4. **A live acceptance check.**
   - It is a manual script, not a test.
   - It makes one call with synthetic data on each DeepSeek route, with a total spend under $0.05.
   - It records latency, tokens, cost and schema validity in `docs/verification.md`.
5. **Rebase the D worktree onto the current `main`.** It was branched at `7c5c005`.

Worker: Codex `gpt-6.2-sol` high, Fast mode off, in worktree `p78-deepseek`. This is trading-safety work, so a different family reviews it afterwards (Antigravity Claude Opus high). Spec: `.bullward-local/specs/p81-D3-deepseek-go-live.md`.

The Prompt 79 F fixes from the Gemini review go to a separate worker. Spec: `.bullward-local/specs/p79-F2-review-fixes.md`.

## Open decision for the owner

- Should automations ever add or drop tickers based on the scanner? For now the scanner only suggests tickers; you add them.
