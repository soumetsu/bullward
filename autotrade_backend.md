# Trade Analyzer and automated trading improvements

## Before starting

Prompt 86 completed integration, schema v13 rollout and verification. Read AGENTS.md, handoffs/current.md, handoffs/unfinished.md, docs/user_preferences.md and docs/design-pipeline.md. Check Git status and confirm the starting revision contains the integrated main baseline. Preserve local changes, including edits to this prompt. Leave deferred branches and running services alone. Do not repeat integration, migration or rollout.

Use one implementation agent. Do not spawn workers or start orchestration. Work in milestones and keep the handoff current. Leave the final diff and verification evidence ready for a separate read-only review by a different model family before merge.

## Objective

Make Trade Analyzer useful with or without a portfolio. Make paper automation simple to operate and improve risk-adjusted performance after realistic costs. Keep automation UI changes small. Improve the analyzer UI wherever needed for clarity and usability. Use the integrated main baseline. Identify what already works, measure it before changing it and extend existing capabilities without duplicating them.

Choose the architecture, algorithms and parameters within the project safeguards. Explain consequential choices and the evidence behind them. Preserve saved configurations, portfolio isolation, history, standing automation and supported paper venues.

## First milestone — Trade Analyzer

Complete and verify this independently before continuing to automation. Share existing market data and indicator utilities where appropriate. Keep the analyzer advisory and separate from order execution. Recheck analyzer behavior after any shared code changes.

### Diagnose repeated WAIT results

The owner reports WAIT across stocks and intermittent symbol-specific cache warnings. Reproduce with representative stocks, horizons and market sessions. Trace the request through quote sourcing, history coverage, indicators, portfolio sizing, deterministic checks, model response, overrides and rendered result. Record the actual causes and distinguish confirmed defects from hypotheses.

Separate the market assessment from account suitability and data availability. Show the primary reason first, what would change the verdict and a practical next action. Distinguish a genuine WAIT for a setup from insufficient evidence, provider failure or a portfolio constraint. Keep useful partial analysis visible. Preserve horizon-specific safeguards and existing API compatibility. Never target a verdict distribution or weaken checks to generate more DO signals.

### Add a visible Stock only / My portfolio choice

Keep the current portfolio behavior as the initial default. Make the mode obvious on both the form and result. Switching modes must clear or invalidate prior results and ignore late responses without changing the globally selected portfolio.

In Stock only, analyze the symbol and horizon independently of account size or holdings. Use an explicit API mode. Omitting portfolio_id currently falls back to the live account in backend/analyzer.py. Skip account lookup entirely, exclude account context from model input, cache keys and output, and omit sizing, exposure and account-specific warnings. Do not substitute fictional equity or fail the analysis for missing equity. Preserve authentication, user isolation and market-data checks. Keep My portfolio sizing and exposure analysis intact.

### Improve data recovery and usability

Investigate backend/analyzer.py, backend/analyzer_routes.py, frontend/src/analyzer.js and the Analyzer and AnalyzerResult components. Distinguish missing historical bars from a cached verdict, stale quote, unsupported symbol, rate limit or provider error. The history loader currently uses fetch=False. Check symbol normalization, interval, lookback and cache invalidation before changing it.

Where supported, recover missing history through existing authorized data paths with bounded timeouts, deduplicated requests and a clear retry action. Avoid repeated model charges. Show data source, as-of time and missing coverage when relevant. Explain when retrying will not help. Never silently display stale results as current.

### Acceptance checks

Use fixtures for justified DO, WAIT and AVOID outcomes, missing and recovered history, delayed quotes, closed markets and unavailable providers. Demonstrate that changing holdings or equity cannot change a Stock only assessment with identical data and mocked AI. Assert no account reads or portfolio data in model requests in that mode. Test cache isolation, rapid symbol and mode changes, portfolio sizing and existing options behavior. Verify both modes and recovery in the rendered UI. Report before-and-after examples and any failures that could not be reproduced.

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

Run targeted regression tests during each milestone. Finish with the full backend and Node suites, Vite build and workstation, standing and demo SmokeTests. Verify the simplified setup, displayed decisions and persisted state. Record checks, failures and limitations in docs/verification.md and update the handoff and architecture documentation.

Provide a concise summary of changed behavior, before-and-after evidence, verification results, remaining risks and decisions requiring owner approval. Identify the files and high-risk paths for the independent reviewer. Do not commit, merge, push or deploy this implementation without approval.
