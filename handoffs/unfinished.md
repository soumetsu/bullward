# Bullward unfinished work

Updated December 21, 2026 against `main` (`362a593`), `soumetsu/p83-integration` (`ef3a305`), and the prepared integration worktree `soumetsu/pre-autotrade-integration`.

## Resolved in Prompt 86 integration (pending review & merge)

- Reconciled `soumetsu/p83-integration` (`ef3a305`, schema v13) with latest `main` (`362a593`, Prompts 84–85 chart holdings, extended hours, fill alerts, dark-mode colors, portfolio timeline).
- **Gemini Finding #3 (stale exit dispatch references & partial-sale settlement):** `_settle_exit`, `_settle_reduce`, `_exit_failed`, `_settle_route_claim`, `_route_exit` (`qty <= 0`), `_recover_error`, `reconcile_entry_fill` (reopen), `_claim_for_exit`, `_claim_webull_exit`, and `_submit_scanner_exit` now clear `sizing.exit_dispatch_ref` and `sizing.exit_fill`; partial `_settle_exit` also updates `exit_state.remaining_quantity`. Added crash/partial-sale/scale-out/reopen restart regressions in `backend/tests/test_wave2_automation.py`.
- **Codex cross-model review fixes (3 High, 3 Medium):** guarded `_route_exit` callbacks and `_settle_exit` with exact dispatch UUID/`expected_ref`; persisted `scale_out_partial` so partial scale-outs retry only the unfilled balance; added `preparing` pre-dispatch ticket phase released safely at startup while keeping `unconfirmed` fenced; drained `asyncio.to_thread` workers on lifespan shutdown in `standing.supervise` and `quick_scanner.run` with real-loop shutdown tests; moved `/api/profiles/{profile}/fills` to a read-only SQLite connection with `paper_pnl(account_id, id)` index; fixed `_keep_sell_profit` to account for execution deltas across all order statuses.
- Validated v9 -> v13 migration on isolated read-only copies of both live databases (all 43 primary tables and 21 key-table SHA-256 digests preserved byte-for-byte; `quick_check=ok`, `foreign_key_check=0`).
- Removed accidentally tracked `.vite/deps/` files, added `/.vite/` to `.gitignore`, included `prompts/83-portfolio-screenshots.md`, and preserved `autotrade_backend.md` untouched for the next session.

## Deferred (intentionally excluded from this integration)

- **Compare UX (`soumetsu/p79-compare-ux`):** 27 uncommitted paths on pre-Prompt-76 base `b26fc52` with 1 critical, 7 important, and 9 minor unfixed review findings (`.bullward-local/specs/p79-review-F-findings.md` and `p79-F2-review-fixes.md`). Worktree preserved untouched for a dedicated F2 pass.
- **Owner-deferred Gemini review findings #1 and #6–8 (Dec 20):** local account authorization hardening, failed AI selection retries, scanner cache and legacy provenance, and scale-out P&L / fill-time exposure.
- **Daily automation review ([Prompt 82](../prompts/82-daily-automation-review.md)):** planned; OpenAI owns daily analysis/lessons and DeepSeek owns the short UI summary. Automatic use of lessons remains unresolved.
- **Spoken alerts and Proxmox homelab move:** see [open ideas](../docs/open-ideas.md) and [migration plan](../Proxmox/migration-plan.md). Workstation reboot persistence is deferred in favor of the homelab move.
- **Scanner, Chat, and legacy engine follow-ups:** Live chart scanner surface, dedicated saved-429 browser assertion, live multi-turn tool/paper-route coverage, directional/correlated exposure policy, paused reversal behavior, incremental live indicators, and exact resume baselining for legacy modes.

## Remaining actions & verification gaps

- **Completed in Prompt 86 rollout:** independent Codex cross-model review completed and all 6 technical findings resolved; integrated changes committed (`082bcc1`), merged to `main`, and pushed to `origin/main`; both live v9 databases backed up to `.bullward-local/backups/market-observations.pre-p86-v9*.sqlite3` and migrated cleanly to v13 with healthy services on `127.0.0.1:8001` and `127.0.0.1:5175`.
- **Next development session:** `autotrade_backend.md` is preserved untouched at repo root and ready for the next session on clean `main`.
- **Verification gaps:** multi-tab sign-in sync, portfolio switching in pop-outs, Windows launcher detachment, overnight Webull market data, and live Webull broker acceptance/cancellation/partial-SELL timing (fixture coverage only; ambiguous legacy exit dispatches require manual reconciliation). Fill notification sell P&L is unavailable when observed records cannot establish cost basis.
- **Dependency pin:** direct dependency pin for `pydantic` in `backend/requirements.txt` remains open (requires owner approval before modifying manifests).
- **Obsolete worktrees/branches eligible for later removal (do not remove without approval):** after `main` is merged and pushed, `Prompt-Planning`, `Proxmox`, `p78-deepseek`, `p78-auto-strategy`, `p83-demo`, `p83-portfolio`, `p83-integration`, `improved-backend`, and backup stashes `d3-rebase` / `e3-rebase` can be reviewed for cleanup; keep `p79-compare-ux` until F2 is completed or explicitly dropped.
