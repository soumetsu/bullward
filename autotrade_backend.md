# Automated trading engine improvements

## Before starting

Treat integration and publication of existing work as a separate task. Read AGENTS.md, handoffs/current.md, handoffs/unfinished.md, docs/user_preferences.md and docs/design-pipeline.md. Verify the handoffs against Git.

Before implementing this prompt, verify that the owner-approved existing work has been reviewed, merged into main where applicable, committed and pushed. Confirm a clean main checkout and matching local and remote main commit IDs. Specifically check the disposition of soumetsu/p83-integration, its database migrations and the open Webull exit settlement finding. If anything is unresolved, report the gaps and stop. This prompt does not authorize merging unrelated branches, committing, pushing or migrating running databases.

Use one implementation agent. Do not spawn workers or start orchestration. Work in milestones and keep the handoff current. Leave the final diff and verification evidence ready for a separate read-only review by a different model family before merge.

## Objective

Make paper automation simple to operate and improve risk-adjusted performance after realistic costs. Focus on the backend and keep frontend changes small. Use the integrated main baseline. Identify what already works, measure it before changing it and extend existing capabilities without duplicating them.

Choose the architecture, algorithms and parameters within the project safeguards. Explain consequential choices and the evidence behind them. Preserve saved configurations, portfolio isolation, history, standing automation and supported paper venues.

## 1. One Auto experience

Replace the manual automation strategy dropdown and OpenAI + SMA choice with one Auto experience. Preserve the user's horizon and three risk settings. Show the active strategies, relevant signals and reasons for selecting, switching or skipping a trade. Keep existing validation warnings and confirmation behavior.

Internally, evaluate applicable strategies by instrument, horizon and market regime. Allow multiple complementary signals or no trade. Define how each risk setting affects entry criteria, sizing and position management within hard limits. Preserve switching limits and avoid churn.

## 2. Indicators and strategy selection

Audit SMA, EMA and the existing indicator registry, signal calculations and selection logic. Examine trend, momentum, volatility, mean reversion, volume, liquidity and market structure. Research and test additional indicators or strategies where they address a measurable gap.

Account for correlated signals, insufficient history, stale data, look-ahead bias and overfitting. Compare additions against the baseline and retain only those supported by evidence as defaults. Keep experimental candidates out of automatic recommendations until validated.

## 3. OpenAI and DeepSeek

Follow AGENTS.md provider responsibilities. Python computes indicators, candidates, sizing and exits. Use DeepSeek for inexpensive screening and strategy checks and OpenAI for strategy recommendations and AI decisions that could lead to orders. Preserve deterministic validation of every proposal.

Choose candle-based, scheduled or event-driven reviews based on expected benefit, latency and cost. Avoid duplicate calls on unchanged information. Define budgets, expiry and safe fallback behavior for missing, stale, conflicting or delayed responses, rate limits and outages.

Keep AI asynchronous. The persistent backend must enforce the Tier 1 latency target without model calls or screenshots. Protective exits must never wait for AI.

## 4. Take-profit and position management

Trace stock, option and 0DTE exit plans from entry through actual fills, monitoring, settlement and restart. Verify existing configurable take-profit rules before replacing them. Require a defined exit plan at entry and reconcile it to actual fills.

Evaluate dynamic profit targets, trailing exits, profit protection and partial exits where supported. Account for executable prices, spreads, volatility, momentum, time decay and expiration. Preserve quote freshness, spot synchronization, liquidity gates, hard stops and mandatory 0DTE flattening.

AI may recommend bounded adjustments to profit targets. Python must enforce limits on magnitude, frequency and cumulative movement. Record the old and new target and rationale. Prevent repeatedly moving targets away from achievable gains. Never widen loss limits, remove protective stops or postpone mandatory exits.

Test partial buys and sells, late fills, rejected orders, pending cancellations, ambiguous broker responses and restarts. Verify that no duplicate exit is submitted and remaining exposure stays protected.

## 5. Intelligent ticker selection

Rank eligible instruments using liquidity, volume, spreads, volatility, relative strength, catalysts and existing portfolio exposure. For options assess both underlying and contract liquidity.

Detect overlapping exposures such as QQQ and QQQM. Compare suitability and current execution conditions, avoid redundant exposure and explain selections and exclusions. Preserve the owner's permitted universe and scanner approval controls. Skipping an entry must never disable management of an existing position.

## 6. Evidence of improvement

Compare the baseline and proposed system on the same data, dates, capital, risk settings and cost assumptions. Evaluate the complete selection, switching, sizing and exit process as well as individual strategies. Use only information available at each simulated decision. Reserve unseen periods for final evaluation.

Use chronological walk-forward tests across market conditions, realistic spread crossing, slippage, fees, delays, intrabar stops and the existing scorecard tax assumptions. Apply the existing adjustable validation thresholds. Report sample sizes, net P&L, cost drag, maximum drawdown, profit factor, expectancy in R, Sharpe, Sortino, trade frequency, concentration, exposure, model usage and estimated cost.

Distinguish measured results from estimates and untested behavior. Identify missing historical option quotes, scanner data or AI context that limits conclusions. Do not claim profitability from in-sample results or synthetic fixtures. Preserve the baseline where proposed changes do not demonstrate improvement.

## 7. Verification and delivery

Use isolated test databases, mocked model calls and paper simulation. Keep production execution disabled. Do not touch running brokerage sessions or start another engine against a shared database or account.

Run targeted regression tests during each milestone. Finish with the full backend and Node suites, Vite build and workstation SmokeTest. Verify the simplified setup, displayed decisions and persisted state. Record checks, failures and limitations in docs/verification.md and update the handoff and architecture documentation.

Provide a concise summary of changed behavior, before-and-after evidence, verification results, remaining risks and decisions requiring owner approval. Identify the files and high-risk paths for the independent reviewer. Do not commit, merge, push or deploy this implementation without approval.
