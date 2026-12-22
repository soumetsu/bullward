# Prompt 87 · Comprehensive review, portfolio management and live brokerage

December 22, 2026. The owner's master prompt, saved verbatim below the planning note.

## Planning note (coordinator)

- **Approved plan:** orchestration with Claude Opus as coordinator.
- **Phases:** Phase 0 kickoff, then milestones A–G:
  - A: review and stabilization;
  - B: CSV management;
  - C: PAPER/LIVE environments, account model and manual accounts;
  - D: read-only brokers;
  - E: locked live manual execution;
  - F: locked live automation;
  - G: final adversarial review.
- **Owner decisions made during planning (2026-12-22):**
  - local checkpoint commits only on `soumetsu/p87-*` branches, after review and a passing gate;
  - merging into main, pushing and migrations need approval at each gate;
  - three merges into main: after A (no schema change), after B+C (v14), after D–G (v15).
- **Integration:** branch `soumetsu/p87-integration`, Orca run `run_36f34cf438b6`. The baseline checkpoint `5948585` is the Dec 21–22 uncommitted main work, copied unchanged.

## Master prompt

### Planning request

Read the entire following specification before planning.

This is a multi-phase development project. Develop a comprehensive implementation and orchestration plan covering all phases.

Explicitly consider the current uncommitted changes on main, cross-model reviewing, worktree allocation, account isolation, database migrations and production brokerage safety.

Available models include Claude Opus, Claude Sonnet, GPT Codex and Antigravity Gemini Neon. Usage availability is currently high, especially for Claude. Prioritize quality and correctness while avoiding unnecessary duplication.

Recommend specific model assignments and effort levels for each task. Use different model families for independent reviews.

Plan to complete the existing application review and stabilization before introducing new brokerage functionality.

Do not begin implementation until I approve the plan.

### Bullward — Comprehensive Review, Portfolio Management and Live Brokerage

#### Objective

Conduct a comprehensive review of Bullward, resolve existing defects, improve the Automated Trading and Trade Analyzer experiences, improve portfolio and watchlist management, and introduce a properly isolated live brokerage environment supporting Webull and Charles Schwab.

The long-term objective is a unified trading workstation supporting both simulated and real brokerage accounts with comparable analytical, manual trading and automation capabilities.

Prioritize correctness, account isolation, capital protection, usability, reliability and maintainability.

#### 1. Preparation and orchestration

Read AGENTS.md, handoffs/current.md, handoffs/unfinished.md, docs/user_preferences.md, docs/design-pipeline.md and relevant recent prompts and verification records.

Inspect the current main branch, working tree, untracked files, recent commits, existing database architecture and running services.

Preserve all existing work, including uncommitted changes.

Begin with an implementation plan covering architecture, dependencies, milestones, risks, testing and integration.

Use parallel independent reviewers where beneficial.

Assign separate reviews for:

- General application correctness and architecture.
- Automated Trading and execution logic.
- Trade Analyzer and decision quality.

Reviewers should independently inspect the implementation and challenge its assumptions.

Use one coordinating implementation agent. Follow the one-writer per worktree rule. Use separate worktrees for parallel implementation only where responsibilities are clearly isolated.

Avoid redundant nested orchestration and unnecessary context usage.

Maintain concise handoffs throughout development.

#### 2. Comprehensive application review

Review the current main branch, including committed, modified and untracked implementation files.

Verify that previous review findings were correctly resolved.

Investigate:

- Incorrect behavior and regressions.
- Backend and frontend inconsistencies.
- Database migrations, locking and concurrency.
- Performance bottlenecks and unnecessary computation.
- Authentication and account ownership.
- Cross-account data leakage.
- API error handling and provider failures.
- Stale application state and cache invalidation.
- Background tasks and resource leaks.
- Restart and recovery behavior.
- Incorrect financial calculations.
- Dead, duplicated or conflicting implementation paths.
- Misleading UI information.

Classify findings by severity and provide supporting evidence.

Resolve confirmed defects, add regression tests and rerun affected verification.

Avoid unrelated rewrites.

Complete this milestone and establish a verified baseline before introducing live brokerage functionality.

#### 3. Independent Automated Trading review

Conduct a dedicated technical and conceptual review of the complete Automated Trading system.

Evaluate whether its decisions make sense from a quantitative, financial, operational and user perspective.

Do not limit the review to whether the code executes successfully.

Review:

- Automatic strategy and horizon selection.
- Indicator correctness and redundant signals.
- Market regime identification.
- Entry and exit timing.
- Position sizing and portfolio exposure.
- Small-account behavior and options overrides.
- Stock, options and 0DTE management.
- Overnight and multi-day positions.
- Stop-loss, take-profit and trailing exits.
- Correlated holdings and sector concentration.
- Watchlist selection and ticker prioritization.
- AI recommendations, provider routing and fallback behavior.
- Strategy switching and excessive trading.
- Market hours, holidays and extended-hours behavior.
- Partial fills, rejected orders and cancellations.
- Automation restart, pause and recovery.
- Historical performance validation and backtest assumptions.

Actively challenge assumptions such as:

- Whether more aggressive settings introduce disproportionate risk.
- Whether small portfolios are being encouraged into unsuitable trades.
- Whether strategy selection suffers from overfitting.
- Whether AI materially improves deterministic decisions.
- Whether automation generates unnecessary transaction costs.
- Whether risk controls remain effective during provider failures.
- Whether standing automation can unexpectedly resume execution.

Investigate both excessive inactivity and excessive trading.

Use realistic transaction costs and out-of-sample testing where available. Distinguish measured performance from assumptions.

Resolve confirmed issues without weakening existing safeguards to manufacture better results.

#### 4. Independent Trade Analyzer review

Conduct a separate technical, conceptual and user-experience review.

Assess whether the analyzer provides useful, accurate and actionable information for someone evaluating an investment or trade.

Review:

- Stock only and portfolio-aware modes.
- DO, WAIT and AVOID verdicts.
- Directional analysis and confidence.
- Entry, exit, stop and target calculations.
- Short-term, swing and long-term analysis.
- Stock and option analysis.
- Market conditions and catalyst information.
- Portfolio suitability and existing exposure.
- Data availability and historical coverage.
- Cache behavior, retries and recovery.
- AI recommendations and deterministic overrides.

Ensure the analyzer can distinguish between:

- An attractive opportunity.
- An unattractive opportunity.
- A potentially attractive opportunity requiring confirmation.
- An unsuitable trade for the selected portfolio.
- Insufficient or unreliable information.

Avoid presenting unavailable data as a negative investment thesis.

Ensure Stock only analysis remains independent of account holdings, balances and purchasing power.

Improve explanations, actionable conditions, data freshness, important risks and the overall presentation of results.

Challenge the quality of the underlying decision methodology.

Do not force a particular distribution of verdicts or weaken legitimate safety checks.

#### 5. Portfolio and watchlist CSV management

Allow existing portfolios and watchlists to be updated or reset by uploading another CSV.

Support:

- Replace existing contents.
- Update matching entries and add new entries.
- Append new entries.
- Existing supported CSV formats.
- Duplicate detection and normalization.
- Validation of quantities, prices and symbols.
- Clear row-specific error reporting.

Display a preview showing additions, modifications, removals, unchanged entries and rejected rows.

Require confirmation before destructive replacement.

Apply confirmed changes atomically and preserve existing data if validation or processing fails.

Preserve portfolio identity, applicable settings and historical records.

Explicitly handle cost basis, realized P&L, historical performance and imported position adjustments without inventing trades.

Prevent imports from creating fictitious investment returns.

Handle active automation safely when replacing its underlying portfolio or watchlist.

CSV imports must never submit brokerage orders, modify broker-authoritative positions or silently overwrite connected brokerage holdings.

#### 6. Trading environment and navigation redesign

Introduce two clearly separated environments:

- PAPER
- LIVE

Provide a distinct and persistent environment switch.

Switching environments should navigate to a dedicated workspace with its own account selection and relevant application state.

Remove redundant Paper Trading wording from general portfolio and account management interfaces where the environment is already clear.

Retain explicit Paper Automation and Live Automation identification.

Keep the active environment unmistakably visible throughout the application, including order tickets, automation controls, pop-outs and confirmation dialogs.

Use text and visual styling together to communicate the environment.

Paper accounts must never appear as selectable live execution accounts.

Live accounts must never appear as selectable paper execution accounts.

Environment separation must be enforced by the server independently of frontend filtering.

Audit all affected interfaces, including:

- Portfolio selection and creation.
- Manual trading.
- Automated trading.
- Trade Analyzer.
- Charts and positions.
- Watchlists.
- Order history.
- Notifications.
- Settings.
- Dashboard.
- Pop-out windows and multiple browser tabs.

Invalidate incompatible pending requests and order drafts when changing environments or accounts.

Opening the Live workspace must never automatically enable real-money execution.

#### 7. Brokerage account architecture

Introduce an extensible brokerage integration architecture supporting:

- Local simulated accounts.
- Webull paper trading.
- Webull live brokerage.
- Charles Schwab live brokerage.
- Manually tracked external accounts.
- Future broker integrations.

Represent account environment, brokerage provider, connection type, ownership, capabilities and execution permissions explicitly.

Never determine execution permissions solely from display names, frontend selections or user-supplied account identifiers.

Keep account identity and execution routing server-authoritative.

Reuse shared analytical and strategy logic where appropriate.

Maintain strictly separated order-routing permissions, credentials, execution state and account-specific risk controls.

Avoid unnecessary duplication of the entire trading engine.

Preserve existing local portfolios, sandbox connections and historical records during migration.

#### 8. Webull live brokerage integration

Research and verify Webull's current official production API documentation, account permissions and supported capabilities.

Inspect the existing Webull market data, sandbox, authentication and brokerage integration.

Implement a separate production brokerage connection.

Support available account discovery, balances, buying power, positions, orders, fills and synchronization.

Do not repurpose sandbox credentials or assume that existing market-data access provides production trading permission.

Implement the authorized read-only connection first.

Where owner authentication, production API approval or additional permissions are required, clearly explain the exact missing step.

Do not invent unsupported functionality or simulate successful broker connections.

#### 9. Charles Schwab brokerage integration

Review the existing Charles Schwab authentication, market-data and streaming implementation.

Verify current official account and trading API requirements.

Extend the integration to support authorized brokerage account discovery, balances, positions, order history and supported trading capabilities.

Preserve the project's approved OAuth callback configuration.

Support valid accounts containing zero cash, zero shares or no current positions.

An empty brokerage account should still be recognized and displayed as a successfully connected account when authentication and account discovery succeed.

Distinguish between empty accounts, unavailable permissions, expired authentication and provider errors.

#### 10. Manually tracked brokerage accounts

Allow users to manually create and maintain externally held portfolios, including:

- Charles Schwab.
- Webull.
- Other brokerage providers.

Support manual position entry, CSV imports, cost basis, quantities, cash balances and applicable performance tracking.

Clearly identify these as manually tracked accounts.

Allow them to participate in analysis and portfolio monitoring.

Manually entered accounts must never be treated as authenticated brokerage connections or receive executable orders.

Where practical, allow a manually tracked portfolio to be reconciled with a subsequently connected brokerage account without duplicating holdings.

#### 11. Data minimization and privacy

Store as little sensitive live brokerage information locally as reasonably possible.

Prefer retrieving current balances, buying power and account information on demand.

Allow local position storage where needed for the requested functionality.

Retain only the minimum additional information required for authentication, account mapping, reconciliation, risk management, duplicate-order prevention and reliable execution recovery.

Explain what is stored locally, why it is needed and its retention behavior.

Keep credentials and tokens protected using existing secure configuration mechanisms.

Never expose sensitive brokerage information through source control, ordinary logs, screenshots, test fixtures or unnecessary AI requests.

Redact account identifiers and sensitive values in diagnostics.

Support safe account disconnection and appropriate local-data removal.

#### 12. Live manual trading and automation

Provide comparable strategy, analysis, manual trading and automation capabilities across paper and live environments where each brokerage supports them.

Account for actual provider permissions, asset eligibility, available buying power and supported order types.

Implement live execution behind explicit, disabled-by-default production configuration.

Require separate activation for each live brokerage account.

Paper trading must never be capable of reaching a production order endpoint, even through malformed requests, stale sessions, incorrect account identifiers or background automation.

Live trading must include:

- Account-specific execution authorization.
- Explicit live automation activation.
- Position and order size limits.
- Maximum daily loss limits.
- Maximum portfolio exposure.
- Options eligibility checks.
- Quote freshness and liquidity checks.
- Duplicate-order prevention.
- Order reconciliation and recovery.
- Emergency automation shutdown.
- Account-level and global kill switches.
- Clear visibility of outstanding orders and positions.

Keep protective position management available when new entries are disabled.

Distinguish stopping automation, cancelling pending orders and liquidating positions.

Never silently liquidate positions when stopping automation.

Do not automatically transfer existing paper automation settings into enabled live automation.

Do not automatically resume live trading after a restart until the account, outstanding orders, positions, permissions and risk state have been reconciled and the required activation policy is satisfied.

Preserve the existing deterministic execution architecture. AI must never bypass execution permissions or risk controls.

#### 13. Development and activation boundaries

Implement the requested functionality through controlled milestones:

A. Existing code review and remediation.
B. CSV and portfolio management improvements.
C. Paper and live environment separation.
D. Read-only brokerage connections.
E. Disabled live manual execution implementation.
F. Disabled live automation implementation.
G. Independent adversarial review and verification.

Development of live trading support does not authorize activation of live trading.

Do not submit, modify or cancel actual brokerage orders, transfer funds, liquidate positions or enable production automation during development and verification.

Request explicit approval before activating any production execution capability or performing a real-money test.

Use isolated databases, mock brokerage responses, simulated fills and authorized sandbox environments.

#### 14. Verification

In addition to the existing AGENTS.md verification requirements, test the following:

- Paper requests targeting live account identifiers.
- Live requests targeting paper accounts.
- Unauthorized account access.
- Cross-environment session and cache contamination.
- Account switching during pending requests.
- Multiple tabs and pop-out windows.
- Stale order drafts.
- Broker disconnection and token expiration.
- Empty Schwab accounts.
- CSV replacement, update and rollback.
- Partial fills and rejected orders.
- Duplicate submissions after timeouts.
- Unknown order status and reconciliation.
- Application crashes and restart recovery.
- Disabled production execution.
- Risk limits and kill switches.
- Loss of market data during automation.

Demonstrate through automated tests that paper automation cannot reach any live brokerage order endpoint.

Use mocked production transports that fail tests immediately if an unexpected production request is attempted.

Run the full backend tests, frontend tests, production build, workstation SmokeTest, standing automation SmokeTest and applicable demo checks.

Record actual verification results and distinguish mocked, sandbox and production-read-only verification.

#### 15. Documentation and completion

Maintain docs/verification.md, docs/design-pipeline.md and the current handoff throughout development.

Document:

- Account and brokerage architecture.
- Paper and live separation.
- Data storage and retention.
- Brokerage authentication requirements.
- Supported and unsupported provider capabilities.
- Live trading activation and emergency shutdown.
- Known limitations and remaining risks.

At completion provide:

1. Independent review findings and their resolution.
2. Summary of implemented features.
3. Architecture and data flow explanation.
4. Verification results.
5. Brokerage connection status.
6. Outstanding owner authentication or approval requirements.
7. Remaining risks and limitations.
8. Proposed commit structure.

Require a final independent cross-model adversarial review, especially for live execution and account isolation.

Do not commit, merge, push, migrate active databases or activate live execution without the appropriate owner approval.

Work autonomously within these boundaries. Resolve ordinary implementation decisions independently and minimize unnecessary questions.
