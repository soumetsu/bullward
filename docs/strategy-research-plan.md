# Continuous strategy research against SPY

[Prompt 103](../prompts/103-persistent-strategy-research.md) · Proposed implementation. The current Lab and Arena continue unchanged. Start at **R0**. Resume from the last signed checkpoint thereafter.

## What to investigate first

Keep the original Multi-Sleeve stock decisions as the control. Measure what happened to each unused dollar, then test one allocation change at a time. More invested capital can amplify poor entries.

The stored continuous screen at `5df0289` covers January 2, 2020 through December 29, 2026. Each book started with $25,000. Exposure is the mean invested fraction just after opening fills, including defensive funds. It measures neither market beta nor time spent invested throughout the day.

| Portfolio | Mean invested | Cumulative net | CAGR | Max drawdown | Trading costs |
| --- | ---: | ---: | ---: | ---: | ---: |
| Reinvested SPY | 100% | 151.23% | 14.08% | 33.70% | Benchmark |
| Original control | 48.22% | 67.82% | 7.68% | 20.58% | $1,631 |
| A · revised entries | 41.42% | 14.72% | 1.98% | 18.81% | $2,087 |
| B · A with a 20% SPY ceiling | 48.48% | 22.74% | 2.97% | 23.31% | $1,899 |
| C · B with declining risk | 48.14% | 22.40% | 2.93% | 22.89% | $1,890 |
| D · C with a 60% SPY ceiling | 60.76% | 20.10% | 2.65% | 21.29% | $1,715 |

Each strategy won **0 of 48** overlapping three-year windows. None of the 35 trials beat SPY. All have incomplete evidence. Treat the figures as diagnostics until missing corporate actions, bars, point-in-time news and event coverage are resolved. The original control needs about **7.40 percentage points more annualized** on this period to clear the return target, and less drawdown. Removing its recorded costs alone would still leave a large shortfall.

Two comparisons set the priorities. B and the control had nearly identical exposure but very different returns. Raising C's SPY ceiling in D added roughly $978 in SPY sleeve profit while momentum profit fell by about $1,589. These are realized, dividend-inclusive sleeve totals from `sim_trades`, including trims. To tell whether the core displaced good stock trades, record the opportunities lost to reservations, exposure limits, slots, execution delays and forced sales.

The control beat its volatility-matched SPY mix (67.82% versus 51.92% cumulative) but missed full SPY by a wide margin. The volatility match uses hindsight. Only the control cleared the current profit-factor, positive-fold, multiple-testing and risk-matched checks together. All five missed the strategy drawdown check. These results justify testing the control's signals under a different allocation policy before rebuilding them.

## What earns a review

- Use one continuous ledger on identical sessions for at least five years. Compare against `backend/benchmark.py` fractional SPY with dividends reinvested. Require **at least +1.00 percentage point CAGR**, **wins in at least 70% of rolling 36-month periods** and **maximum drawdown ≤ min(20%, SPY drawdown)**. Apply unrounded gates after spreads, slippage, fees and AI costs. Show taxes separately and retain the strategy's after-tax check.
- Preserve both configured and default scorecards. The current default applies a **10% drawdown cap** to the same strategy screen, plus profit factor ≥1.3, ≥100 trades, a majority of positive folds and positive after-tax net. Show both drawdown tests so a portfolio under 20% cannot appear qualified on that basis alone. Preserve the multiple-testing correction, risk-matched SPY check and stress and forward evidence rules. Count the full search across revisions, including discarded results. Retries must not inflate the count. Never use the ex-post matched weight to size a trade.
- Missing mandatory evidence means **insufficient data**. Label exploratory results clearly. Preserve known blackouts, flag missing dates and keep the existing forward policy unchanged. Use Schwab prices, issuer data and licensed imports, with at most two cached Massive action requests nightly when news is idle. Stop on throttling. No new purchases.
- Treat previously viewed history as development data. Freeze the decision rule before evaluating a later segment. Use expanding training windows, purge trades crossing selection boundaries and carry the portfolio through evaluation folds. Report per-year effects, worst rolling interval, turnover, beta, upside/downside capture and uncertainty using blocks of consecutive sessions. Overlapping windows are dependent. Reserve new, unseen sessions for prospective confirmation. A backtest cannot guarantee a future advantage.

## A bounded campaign

| Stop | Work authorized in that stage | Deliverable and decision |
| --- | --- | --- |
| **R0 · Reproduce** | Export a read-only snapshot scoped to the owner. Reuse the existing seven scenarios and five variants. Verify the 35 stored results before rerunning on identical inputs. | Reconcile daily equity, dividends owed vs paid, costs, splits, trims and end balances. Match to cents and stored rounding. If the original inputs have changed, keep the old results and label a fresh baseline with a new hash. Stop on unexplained differences. |
| **R1 · Attribute** | For every session split wealth into equity funds, stocks, defensive funds, uninvested cash, committed cash and receivables without double counting. Log target vs actual exposure, open risk and the first binding constraint on each rejected entry. | Show net contribution by sleeve, regime and position size. Compare with SPY at the same prior-decision allocation and a zero-interest cash remainder, then with executable defensive holdings. Show why a trade could not fill. Decide which bottleneck to address. |
| **R2 · Allocate** | Run the control and six predeclared policies below with unchanged stock logic. Complete all seven screens before examining results. | Publish the full table and matched differences. Drop anything dominated on both net return and drawdown. If nothing improves the control within risk limits, stop and revisit the hypothesis. |
| **R3 · Improve selection** | Separately disable each active sleeve, test a weekly rank refresh with a retention band, and test the existing declining-risk schedule versus fixed capped risk. Change one factor per comparison. | Keep at most two candidates. Require gains outside the tuning periods and identify dependence on individual symbols, one year, exits or turnover. Do not combine winners without a new recorded trial. |
| **R4 · Challenge** | Freeze finalists. Run the existing early, small, large, doubled-cost, one-bar-delay and no-metals scenarios. Add missing-quote, no-interest, concentration and adverse-gap tests. Repeat at $5k, $25k and $100k with integer shares. | Independently audit causality, allocator parity and scorecards. Reject failures, identify data blockers, or request a prospective comparison. Failed screens remain visible. |
| **R5 · Observe** | Only after approval, register a new policy version with matched control and no broker permissions. Preserve the existing comparison. | Preview at 20 verified sessions. First human review at 126, then every 63. Keep the existing outage allowance and include allowed days in returns. No automatic paper changes or LIVE activation. |

### R2 policies

Evaluate the control, then the control with each combination of a **0%, 20% or 60%** SPY ceiling and **idle cash or a defensive fund** as the residual. The six combinations include a no-core cash baseline. Retain the original control as a separate reference with its existing defensive rule. The 60% ceiling is historical only. A ceiling is never a minimum exposure.

For the six new tests use the prior close's existing regime to allow the full ceiling, half or zero. Reserve cash for approved stocks and costs first. Use only actually available funds, execute at the next eligible quote, and skip uneconomic adjustments. Rebalance the core weekly or on a regime change, retaining daily protection and immediate risk reductions. Test a five-point rebalance band for discretionary adjustments. Use eligible SGOV or SHY only with verified prices and distributions. Otherwise hold cash and mark missing evidence. Never count both a fund's return and assumed interest. Enforce existing stop, liquidity, cluster, per-name and cash constraints, with no borrowing. Record small-account rounding and unfillable allocations. Keep options separate until synchronized executable quotes support a complete replay.

### If drawdown is still binding

Run a separate approved comparison against the original control. First isolate the existing C/D taper. Risk per entry starts no higher than the lower of 1.5% and the profile limit, falls to 1% at a $50k closing peak and 0.75% at $100k, and stays capped. Never raise risk after a loss to make up the difference. Compare the dollar-based taper with one keyed to growth from initial equity so different starting balances can be evaluated fairly.

Separately test scaling exposure down as trailing volatility rises. Freeze one diagnostic rule before starting, for example a multiplier of `min(1, 10% / trailing annualized volatility)` estimated on 63 prior daily control returns, applied to the next eligible rebalance. Maintain an unscaled reference book for those returns. Require a full warm-up and valid estimates. Measure missed rebounds, gap losses and turnover alongside downside capture. A volatility target cannot enforce a maximum drawdown. Reject outcomes that breach either drawdown check.

## Persistence and controls to build

1. **Isolation.** Add a research-only CLI and Lab panel alongside `scripts/spy_research.py`. Export immutable data with a fixed as-of, calendar, universe membership, source revisions and checksums. Keep code, dependencies, trial definitions, seeds, costs and gates in a versioned manifest. No editing modules in the active Arena or historical fingerprint. Evaluate candidate logic in a separate versioned package against fixture parity tests. The worker receives a minimal dataset and a private research store, no service environment, broker credentials, network, order adapter or live database mount.
2. **Journal.** Use a dedicated SQLite file with migrations centralized in `backend/database.py`. Store campaign, parent revision, plan hash, approvals, trial hash, attempts, leases, heartbeats, budget, results and artifact hashes. Scope every read and action by signed-in profile and guard writes. Use one lease holder, unique trial keys, atomic result publication and bounded retries. Write artifacts to a temporary path, verify, then atomically rename. Reconcile any orphaned artifacts after a crash.
3. **Schedule.** Proposed default is one low-priority worker, outside trading hours, up to two hours or ten new trials per night, zero paid calls. Yield to backups, feed jobs and disk pressure. At a nightly resource limit persist progress and continue in the next approved window. A manual pause, integrity error, exhausted campaign budget or stage boundary stays stopped across reboots. Never let a timer clear a review hold.
4. **Checkpoint.** Seal a report after every stage or 35 new trials, whichever comes first. Include parent, hashes, exact counts, rejected variants, all metrics, coverage gaps, budget used, decision, next hypothesis and remaining work. Show these on a phone with **Pause**, **Resume**, **Approve next stage**, **Fork with edits** and **Archive**. A fork keeps the original evidence and resets dependent evaluations. Resume the first unfinished trial only when inputs match. Restart an interrupted trial from its frozen inputs. No self-editing production code.
5. **Prove recovery.** Kill the worker mid-trial, attempt a second lease, change a snapshot, replay a duplicate result, pause through a reboot, deny another profile and restore onto a fresh VM. Require identical reports, no duplicate trials or costs, unchanged Arena signatures, and zero order or provider calls. Complete cross-model review and the repository test gate before enabling the timer.

## How another cycle starts

At each stop, rank the largest measured shortfalls and suggest a bounded follow-up from the approved test families. If losing stock entries dominate, test selection before increasing exposure. If turnover erases gains, test the rebalance band. If deployable cash is the main drag, test the core against a passive mix. Report a negative result when no candidate improves the control. After two cycles without progress, require a new hypothesis or new data before spending more compute. Never expand the parameter grid automatically.

Once a campaign has a frozen candidate, refresh coverage and attribution weekly on newly closed sessions. Keep incoming observations separate from tuning data. A monthly checkpoint can propose a new development revision, with any inspected period marked as explored. Only an explicit decision can start that revision or replace a prospective test.

**Next session** — implement R0 and the journal first. Demonstrate interruption and recovery on fixtures, then run one approved baseline and stop. The [Proxmox plan](../Proxmox/migration-plan.md) includes the journal, artifacts and snapshots in migration and backup tests.
