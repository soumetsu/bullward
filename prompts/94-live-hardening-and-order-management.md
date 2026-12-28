# Prompt 94 · Pre-Unlock LIVE Hardening, All-Account Order Modify/Cancel & Extensive Non-Local Tests

December 27, 2026. Implements all verified findings from the 3-family read-only LIVE execution & automation review at `fd1dfea` (Codex `gpt-6.2-sol` High, Claude Opus `claude-opus-5-6` XHigh, Gemini Neon) together with the owner's December 27 product decisions.

## Safety & Hard Invariants
- Both real-money locks (`LIVE_EXECUTION_ACTIVATION_ALLOWED = False` and `LIVE_AUTOMATION_ACTIVATION_ALLOWED = False` in `backend/live_execution.py`) remain `False`.
- Database schema stays at **v19** (zero live DB migration).
- Zero new package dependencies; `archive/`, `.env`, and broker token files untouched; zero live or Webull paper broker calls during development or tests.
- Every new or changed write route enforces `auth.require_book_write` (paper/Webull paper) or `live_session` + `EnvironmentGuard` (LIVE).

## Owner Decisions Implemented
1. **Manual LIVE market buys (`H8`):** Convert manual LIVE market buys on stocks/ETFs to capped marketable limit orders bounded by server-side notional/cash/position caps (preserving immediate fills without breaching hard limits).
2. **Manual LIVE 0DTE options (`H9`):** Do not block manual LIVE 0DTE option entries; show a clear End-of-Day expiry warning (automated 0DTE rules untouched).
3. **Kill switch modes (`M1`):** Expose both `kill_new_risk` (stops new entries, allows broker stops & automated exits) and `halt_all` (stops new entries & automated strategy sells, preserves resting broker stops) in the LIVE UI; forbid downgrading `halt_all → kill_new_risk` without typed `RE-ARM` and restrict global release to profiles with LIVE accounts.
4. **Limit edits during open positions (`M7`):** Allow exits and liquidation on previously activated LIVE accounts under the same connection generation even after limits change.
4a. **Modify & cancel existing orders across all account types + extensive non-local tests:**
   - **Local Paper:** Atomic `POST /api/paper/orders/{order_id}/modify` + improved cancel and inline blotter UI.
   - **Webull Paper (non-local):** User-facing `POST /api/paper/webull/orders/{ref}/cancel` and `POST /api/paper/webull/orders/{ref}/modify` (`orders/replace`) with symbol locks, automated-order protection, snapshot refresh, blotter UI, and extensive mocked non-local tests.
   - **LIVE Broker (non-local Schwab + dormant Webull transport):** Two-step Prepare → Confirm order replacement (`PUT /trader/v1/accounts/{hash}/orders/{orderId}` on Schwab, `POST /trading/orders/replace` + strike/payload hardening on dormant Webull), excluding the replaced order from gate double-counting, with inline Modify/Cancel UI in `LiveOrders.vue` and extensive mocked LIVE tests.
5. **LIVE automation scope (`M8`):** No extra lock blocking existing intraday LIVE automation while Multi-Sleeve LIVE is not yet built (owner avoids manually; code activation lock stays `False`).
6. **LIVE danger alerts (`M6`):** Enable browser `Notification` alerts (deduplicated, zero account data) and a cross-page LIVE danger banner visible on PAPER tabs; defer self-hosted push alerts.

## Pre-Unlock Code Hardening Included
- **H1:** Auto-resolve unplaced `unknown` protective sell after 2 consecutive complete order reads past `MATCH_WINDOW` with zero candidates; fix alert wording.
- **H2:** Allow `purpose="protect"` on confirmed entry fills during position lag when flat before entry & no outside orders exist; tighten unprotected alert wait from 120s to 15s.
- **H3:** Add bounded `live_execution.drain(timeout)` before `shutdown_default_executor` in `backend/main.py:_shutdown`; raise `TimeoutStopSec` to 45s in `scripts/services.py`.
- **H4:** Revalidate locks/generation/epoch/freshness immediately after transport preflight (token + limiter) before HTTP dispatch.
- **H5:** Safe emergency liquidation (entries cancelled first, stops cancelled only per reviewed sellable holding, best-effort cancel audit notes, clear `left_behind` only on full `filled`).
- **H6:** Never close an automation lot while its entry intent is `unknown` or non-final.
- **H7:** Conservative buy-fill lag exposure/cash charge over `POSITIONS_LAG`.
- **H10:** Widen Schwab GTC order visibility to 180 days in 59-day slices.
- **M2–M5, M9, M10, L1–L7:** `poll_order_quotes` crash guard + stale-quote alert; retry `unsent`/401/429 cancels + unlock-wide `RATE_RESERVE`; account-scoped session daily-loss latch + account-wide automation day counters; monotonic late fill updates on recent terminal orders; option multiplier/approval hardening; `liveAutomation.js` multi-stop coverage sum; GTC selector for manual LIVE sell stops; `live_verify.py` transport tripwires & redaction list; late partial-fill `exit_state` rebase; startup recovery retry; `design-pipeline.md` sync.

## Orchestration Plan (`run_d7e7bcba3f68`)
- `p94-live-backend` (Codex `gpt-6.2-sol`, High, Fast off): LIVE backend hardening, Schwab/Webull replace, shutdown drain, extensive LIVE test suite.
- `p94-paper-webull-orders` (Claude `claude-opus-5-6`, High): Local paper modify + Webull paper cancel/modify + extensive non-local Webull paper test suite.
- `p94-live-and-order-ui` (Claude `claude-sonnet-5-6`, Medium): Both kill modes, browser alerts + cross-page danger banner, multi-stop fix, GTC manual stops, and all-account Modify/Cancel UI.
- Mandatory cross-family adversarial reviews (Codex reviews both Claude slices; Claude Opus + Gemini review Codex slice) followed by full verification gate before owner approval.
