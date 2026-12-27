# Bullward automated trading review

**Scope** · Backend at `d3bb88f` · Paper trading, historical simulation, and the disabled live path · Independent review of [the algorithm walkthrough](automated-trading-algorithm.md)

**Decision I would make today** — Keep the Python execution engine. Keep real-money execution locked. Stop using a passing intraday scorecard as evidence that the corresponding automation will perform as advertised. First establish that the software trades the rule it tested and can account for every share from submission to final sale.

The most consequential result was a change from **92 trades to 39** on the same synthetic price series when one exit rule was disabled. Both runs used the same entry indicator. Most intraday strategies effectively lose that exit when they move from backtest to paper. The experiment measures sensitivity to the discrepancy. It tells us nothing about which version makes money in markets.

| If you have time for one decision… | My recommendation | What would change my mind |
|---|---|---|
| Can the backtest qualify the current system? | Use it to generate candidates only. | Replay and paper agree on the same inputs, then a frozen portfolio policy passes on fresh data. |
| Should the strategy library grow? | Freeze it during validation. | A new family adds a demonstrably different source of returns after trading costs. |
| Should AI control more decisions? | Record its choices alongside a deterministic baseline. | Paired results show an improvement after delays, missed trades and model costs. |
| Should stocks and options share evidence? | Separate them, including calls and puts. | A contract-level test demonstrates the specific translation from stock signal to option trade. |
| Should the whole system be rewritten? | Replace duplicated trading rules first. | If identical event streams still produce unexplained decisions, replace the simulation architecture. |

[How it works](#how-it-works) · [Highest priorities](#highest-priorities) · [Research and execution](#research-and-execution) · [Portfolio risk](#portfolio-risk) · [Data and operations](#data-and-operations) · [AI and selection](#ai-and-selection) · [Alternatives](#alternative-paths) · [Decision plan](#decision-plan) · [Review limits](#review-limits)

## How it works

1. **Research.** For each ticker, horizon, interval and strategy family, a rolling walk-forward search chooses parameters and exits on training data and evaluates them on subsequent periods. It joins the test periods into a scorecard. Defaults include a positive after-tax result, profit factor of at least 1.3, maximum drawdown of at most 10%, at least 100 trades and a majority of profitable test periods. Automatic eligibility adds a search penalty, volatility-scaled SPY comparison and simulation version check.
2. **Selection.** Python ranks candidates. A standing run can select a horizon and up to three strategies per symbol. DeepSeek assesses fit and OpenAI selects from a constrained shortlist, with fallback rules. The scanner can change which symbols get attention or join an opted-in run. Switch limits constrain turnover.
3. **Decision.** A backend task checks completed bars. Moving averages, MACD, RSI, ADX, VWAP, opening-range and composite rules produce states and changes of state. Votes, opposition, holdings, quote quality, overlap, position size and session rules narrow the possible actions. In reviewed mode the model can decline a Python-authorized action. A failed required review skips the order.
4. **Execution.** Local paper stocks use trade observations and modeled costs. Webull paper uses broker tickets and reconciliation. Options have their own liquidity, timing, sizing and price handling. These venues have materially different fill behavior.
5. **Management.** A separate loop checks positions approximately every two seconds. It handles stops, trailing, partial sales, targets, reversals and session deadlines. News and target advice can change management inputs asynchronously. A two-second polling interval gives no guarantee of a two-second fill.
6. **Live boundary.** Both activation constants are false in [live_execution.py](../backend/live_execution.py#L51). The disabled automated path is narrower, with stricter hours, fewer instruments and positions, and no model or news review. Successful paper results for the full product would still leave that distinct policy untested.

**Worth preserving.** Server-side ownership, deterministic sizing, a separate exit loop, parameter validation, cached structured model input, refusal to blindly resend unknown broker orders, walk-forward evaluation, modeled costs, conservative stop-first ordering on ambiguous bars, and explicit live locks all have value. The weakness is the gap between the assumptions these parts make about one another.

## Highest priorities

Severity reflects potential impact on evidence, ownership or exposure. A finding in disabled code is a prerequisite for future activation, not a report of a live incident. All code references below are relative to `backend/` at the reviewed revision.

| Priority | Finding | First acceptance test |
|---|---|---|
| P0 | A run can sell paper shares it never opened. | With 40 manually held shares and zero assigned to the run, a bearish signal sells zero. |
| P0 | A working paper buy can outlive the intended flatten time. | Simulate an unfilled order, a cancel in flight and a late partial fill across the cutoff. Reconcile to zero or show unresolved exposure. |
| P0 | A stale option price can become a local paper fill. | With no executable market, a forced sale stays unresolved and cannot book a realized profit. |
| P0 | The historical and running intraday exits disagree. | For each family, compare regime, exit reason and time on identical bars. |
| P0 before live | Partially filled orders can wait for protection. A kill also inhibits software sales. | Show who protects every filled share during delayed confirmation, rejection, restart and kill. |
| P0 before live | Published-settings evidence multiplies an already summed trade count. | Ten total trades across ten periods fail a 100-trade minimum. |
| P1 | Eligibility transfers across intervals while the tested entry and exit rules disappear. | A five-minute card alone cannot certify a one-minute policy. |

### 1. The run can sell somebody else's paper position

[signal_core.py:267](../backend/signal_core.py#L267) explicitly lets the primary strategy's down crossover signal a sale when shares exist without a managed position. [paper_automation.py:1666](../backend/paper_automation.py#L1666) can authorize a sale with no position ID. The quantity fallback in [paper_automation.py:2388](../backend/paper_automation.py#L2388) returns the entire holding when there is no managed quantity.

This is intentional behavior in an existing [regression test](../backend/tests/test_review_fixes_w7_live.py#L155). A synthetic 40-share case also returned the exit decision and a quantity of 40. That was a decision check, with no broker submission. The concern applies to the ordinary paper crossover path. Scanner and managed-lot exits have separate safeguards.

**Decision required.** Does enabling a run delegate authority over the whole paper book or just its own lots? I would require explicit adoption of existing shares, cap every sale at the assigned unsold balance less pending sales, and freeze automation on an unexplained broker difference. If whole-book management is intentional, show the exact quantity being delegated before starting.

### 2. A deadline for submitting buys leaves working orders behind

[venues.py:519](../backend/venues.py#L519) lets an unfilled automated buy rest for the longer of five minutes or one strategy bar. Its cancellation checks include partial fills, pause, stop, option timing and standing controls. [standing.py:270](../backend/standing.py#L270) checks the market close and loss blocks. The ordinary stock profile's earlier flatten deadline is missing from that combination.

On a normal 16:00 ET close, a 15-minute buy submitted at 15:46 was still **not due for cancellation at 15:59** in the isolated check. Paper would already have stopped new entries at 15:50 and attempted to flatten at 15:55. A late fill can reopen exposure after the intended exit. The check established the cancellation decision, not a particular broker fill.

**Change.** Expire a working buy at the earliest applicable cutoff, leaving time for cancellation. Reconcile fills that race the cancel. Define flat as confirmed zero holdings, zero working entries and zero unresolved tickets. Test early closes and intermittent broker access.

### 3. Local paper options can book a price invented by the exit policy

A time-based exit must still act without a fresh quote. [paper_automation.py:3638](../backend/paper_automation.py#L3638) can derive a fallback sell limit from an old bid or stored mark. For a protective local option sale, [venues.py:989](../backend/venues.py#L989) uses the limit itself as the price. The crossing check then compares the number with itself.

A synthetic bid of **$4.00**, delayed by 15 minutes, produced a forced **$3.60** sell limit and a local fill at **$3.60**. A haircut offers no evidence a buyer existed there. A real broker could leave the limit unfilled. The bias can run either way.

**Change.** Keep the forced exit request, its limit, a valuation estimate and an execution report as distinct records. Show the position as unresolved until a qualifying market observation or venue report supports the fill. Include these unresolved trades in risk reports.

### 4. Seven of eight intraday strategies lose an exit rule

The intraday sweep enables regime exits. The backtest independently computes an ADX regime using a 14-period calculation and threshold 22. The running engine reads the regime from the strategy's own components. For EMA, SMA, MACD, RSI, VWAP, opening-range breakout and RSI+EMA+VWAP, that regime is unknown. Unknown never triggers the range exit. Even ADX can use 28 in trading where research used 22.

See [sweep.py:239](../backend/sweep.py#L239), [backtest.py:684](../backend/backtest.py#L684), [backtest.py:819](../backend/backtest.py#L819), [indicators.py:1099](../backend/indicators.py#L1099), [signal_core.py:441](../backend/signal_core.py#L441), [exits.py:334](../backend/exits.py#L334) and [live_automation.py:775](../backend/live_automation.py#L775).

| Synthetic EMA comparison | Trades | Exits attributed to regime |
|---|---:|---:|
| Historical regime exit enabled | 92 | 84 |
| Same input with that exit disabled | 39 | 0 |

The sample used 20 synthetic mean-reverting sessions of 15-minute bars, seed 781. Closing earlier frees capacity to re-enter, which is why the difference also changes entry counts. The second run isolates one rule. It does not reproduce every feature of the paper engine.

**Decision required.** Make regime a shared independent input, or remove regime exits everywhere, or make them specific to strategies that produce a regime. Define what missing data means. Version the rule, retire affected scorecards from automatic qualification and rerun. Choosing the historically best version after seeing this comparison would introduce another selection step.

### 5. The disabled live path can leave a partial fill without immediate protection

[Live lot reconciliation](../backend/live_automation.py#L726) can keep a partially filled entry in the opening state pending cancellation. The explicit waiting window is 20 seconds plus 30 seconds. [Position management](../backend/live_automation.py#L952) skips opening lots. This is a potential delay from dispatch, not a guaranteed maximum exposure time. Incomplete broker data can extend uncertainty.

[Protection logic](../backend/live_automation.py#L1062) stops submitting after three rejected protective orders. A software stop depends on the process, a reconciled position and permission to sell. [Kill handling](../backend/live_automation.py#L1225) also blocks automated sales including flattening. A working broker stop may remain. Killing automation and liquidating an account are different operations.

**Change before activation.** Require a quantity-by-quantity protection record from the first confirmed fill. Test a later fill during stop replacement, loss of connectivity, failure to cancel and rejected protection. Distinguish blocking new risk, preserving broker protection, emergency liquidation and manual takeover. Never claim a position is flat or protected based on a submitted request alone. Even a working stop can execute far from its trigger during volatility, as [FINRA explains](https://www.finra.org/sites/default/files/notice_other_file_ref/Regulatory-Notice-16-19.pdf).

### 6. Published-settings minimum can count the same trades repeatedly

[sweep.py:484](../backend/sweep.py#L484) sums trades over the folds that selected the published variant. [recommend.py:527](../backend/recommend.py#L527) tests `trades * folds < min_trades`. Ten total trades across ten folds become 100 for this check. The overall rolling scorecard must still satisfy its other tests. This flaw concerns the separate evidence requirement for the exact settings that would trade.

**Change.** Compare the summed trade count directly with the intended minimum. If coverage over time matters, impose a separate minimum number of distinct periods and report concentration. Test 10, 99, 100 and 101 actual trades with different fold counts.

### 7. Evidence crosses intervals while trading rules change

When exact evidence is missing, [strategy_selection.py:347](../backend/strategy_selection.py#L347) can borrow a card from the same horizon. [Member construction](../backend/strategy_selection.py#L411) then drops the validated state entry and exit profile, reverting to a crossover and defaults. An [existing test](../backend/tests/test_p87_selection.py#L112) specifically permits five-minute evidence to activate a one-minute member.

A five-minute lookback and a one-minute lookback with identical parameters span different amounts of market time. An already bullish state and a fresh bullish crossover also authorize different entries. **Use exact evidence for automatic qualification.** Keep related results visible as research leads, with the actual interval and rule differences clearly identified.

## Research and execution

### What a pass actually establishes

A passing card describes one historical **selection procedure** on one ticker under a particular simulator. It is evidence worth keeping. The claim gets progressively weaker as the system changes settings, combines votes, varies leverage, introduces an AI veto, trades a different instrument and lets other positions compete for capital.

| Question | What the current evidence covers | What remains to measure |
|---|---|---|
| Do indicator implementations agree? | 408 raw signal comparisons matched across 68 variants and six synthetic data prefixes. | Broader data conditions, warm-up, session boundaries, invalid data and every downstream decision. |
| Does the family generalize? | Rolling training choices are tested on later periods. | Performance of the entire research and deployment process on a final untouched period. |
| Will today's parameters work? | A subset of test periods used the latest variant. | Exact settings, entry type, horizon and exit rules under the intended risk policy. |
| Does the portfolio work? | Individual cards and deterministic exposure checks. | Concurrent opportunities, cash contention, rejected entries, switches, drawdown, scanner additions and shared outages. |
| Will an order fill? | Modeled friction and venue-specific paper behavior. | Executable size, latency, missed fills, partial fills and adverse price movement by venue. |

### Historical assumptions that can change the result

| Issue | Consequence | Suggested comparison |
|---|---|---|
| **Session boundaries** · [backtest.py:819](../backend/backtest.py#L819), [paper_automation.py:2607](../backend/paper_automation.py#L2607), [live_automation.py:42](../backend/live_automation.py#L42) | A synthetic historical entry filled at 15:55 ET. Regular full-day paper profiles can stop buying at 15:50 and flatten at 15:55. Disabled live automation buys from 09:45 until 15:30 and flattens at 15:45. | Replay each venue's real window, exchange holidays and early closes. Show how much return comes from excluded minutes. |
| **Stop cadence** · [signal_core.py:574](../backend/signal_core.py#L574) | Paper updates from completed one-minute bars and fresh prints. A 15-minute or hourly test can miss a favorable move that raises a stop before a reversal. | Use a common fine-grained event stream for management, with slower bars for entries. Flag ambiguous paths when finer data is absent. |
| **Entry reference** · [backtest.py:748](../backend/backtest.py#L748), [paper_automation.py:2654](../backend/paper_automation.py#L2654) | The simulation initializes exits from the reference before execution friction. Paper can rebase to the fill. This changes stop distance from cost basis, target reachability and realized risk. | Give both engines an identical adverse fill and compare every exit level. |
| **Limit fills** · [backtest.py:601](../backend/backtest.py#L601) and [843](../backend/backtest.py#L843) | Targets and reductions can book at the touched limit with zero modeled spread, slippage and delay on that leg. Fees can still apply. A touch does not settle queue position or available size. | Compare touch, trade-through, partial and missed-fill assumptions. |
| **Spread gates** · [horizons.py:140](../backend/horizons.py#L140), [backtest.py:739](../backend/backtest.py#L739) | Standard history conversion drops bid and ask. The test charges estimated spread but cannot reconstruct which entries the running quote gate would reject. | Track the share of entries with measured quotes. Replay recorded refusals, especially at the open and during spikes. |
| **Position size** · [horizons.py:390](../backend/horizons.py#L390), [backtest.py:84](../backend/backtest.py#L84) | Research uses 0.5% risk and can use up to all cash. Paper defaults vary from 0.5% to 1.5% risk and 15% to 20% position caps. Rounding and binding caps change which trades fit. | Rerun with the actual starting equity, caps, buying power and concurrent positions. Recompute drawdown and benchmark returns. |
| **Combination effects** · [signal_core.py:220](../backend/signal_core.py#L220), [exits.py:537](../backend/exits.py#L537) | Single-family tests omit combined opposition, conservative confirmation, changed exits, selection churn, AI declines, cooldowns and shared risk limits. | Replay the entire run beside each component and report the incremental effect of each layer. |

### Statistical weaknesses

- **The luck hurdle is a ranking heuristic.** [sweep.py:179](../backend/sweep.py#L179) estimates the expected maximum of independent standard normals. For 544 trials it is about 3.08. Under that illustrative null, the chance that at least one exceeds the hurdle is approximately `1 − Φ(3.08)^544 ≈ 43%`. That percentage applies solely to the isolated hurdle under those assumptions. It is **not** the false-positive rate of Bullward or a probability that a selected strategy loses. The full gate adds other checks. Nearby variants are dependent and searches across symbols and repeated redesigns also count.
- **The winner can change identities.** [sweep.py:478](../backend/sweep.py#L478) assembles a rolling result and publishes the latest choice. That choice may have appeared rarely or lost money in the periods in which it was used. Paper can warn and continue. Show the rolling result and the exact variant separately, including how much of each came from a single regime or exceptional day.
- **A trade count can exaggerate independent evidence.** Many trades during a single market move or across similar symbols can share one cause. Report distributions by session, market regime and symbol. Resample blocks of sessions and compare across different block lengths. Document the assumptions and uncertainty.
- **A reused test set becomes development data.** Future design decisions based on these same scores can overfit even with correct fold chronology. Save an untouched final period, freeze the whole selection process first and record each research trial. See [Bailey et al., The Probability of Backtest Overfitting](https://www.davidhbailey.com/dhbpapers/overfitting.pdf).
- **The benchmark answers only one question.** Volatility-scaled SPY is useful. Add cash, buying and holding the same universe, and a simple strategy with equal exposure and costs. Report pre-tax and after-tax outcomes separately. A flat tax assumption is a scenario. It cannot establish an individual account's future net return.
- **Most signals share inputs.** EMA, SMA and MACD can agree because all respond to related price trends. Different style labels or an extra vote give no statistical guarantee of independence. Compare overlapping entry times, incremental return and joint losses before assigning value to consensus.

## Portfolio risk

### The most revealing sizing example

[option_strategy.py:137](../backend/option_strategy.py#L137) allows an opt-in exception for accounts below $6,000. When ordinary sizing permits zero contracts, one contract can still be admitted within buying power and a 50% premium cap.

| Synthetic example | Amount |
|---|---:|
| Equity | $5,000 |
| Normal 1% risk budget | $50 |
| One contract at $20 × 100 | $2,000, or 40% of equity |
| Hard-stop sizing distance and modeled slippage | ($7.00 + $0.05) × 100 |
| Modeled sizing risk | **$705, or 14.1% of equity and 14.1 times the budget** |

The $705 is the sizing calculation. An active trail may start tighter. Neither distance guarantees the realized loss. The premium itself can be lost on a long option, as the [Options Industry Council explains](https://www.optionseducation.org/optionsoverview/leverage-risk). The exception changes the meaning of the risk setting precisely when the contract is too large to fit it. My preference is to skip the order or isolate exceptions in a separate paper experiment.

### Where risk can accumulate

1. **A daily loss halt stops adding exposure.** [standing.py:204](../backend/standing.py#L204) checks equity against a session baseline. Open positions keep their own exits. A daily limit therefore cannot guarantee the final loss, nor does it lock in gains from the session peak. Display the current loss, remaining planned risk and stress loss separately.
2. **Sizing is local to the trade.** Five positions each carrying 1% planned risk could represent 5% combined stop risk before gaps, even with a 2% daily entry halt. This illustration assumes no tighter cap binds. Include working entries and partials in a portfolio risk reservation. Stress correlated names selling off together.
3. **Correlation checks have blind spots.** [ticker_ranking.py:156](../backend/ticker_ranking.py#L156) and [207](../backend/ticker_ranking.py#L207) use overlap groups and historical relationships. Sparse pairs can fall back to curated groups. Unreadable data and insufficient shared history are distinct cases. An unclassified pair may carry common exposure, and absolute correlation can group offsetting positions. Report coverage and direction.
4. **Stale marks can delay loss discovery.** [standing.py:93](../backend/standing.py#L93) treats local holdings differently from fresh linked snapshots. Last trades, cost basis and imported marks can stand in for current value. Expose mark age and suppress new risk if material exposure cannot be valued reliably.
5. **Overrides can dominate labels.** [paper_automation.py:1293](../backend/paper_automation.py#L1293) permits per-trade risk as high as 5%. Show the effective dollar risk, binding cap and exception reason on the actual decision.
6. **The event guard needs data.** [exits.py:506](../backend/exits.py#L506) defaults to an empty event calendar. An absent schedule and a verified event-free day should have different statuses. News review cannot prove when an earnings release is scheduled.

### Options need their own research program

A profitable long-stock rule supplies little evidence about buying a put on the opposite signal. Even a correct directional call can lose through changes in implied volatility, time remaining, or execution costs. [Option pricing depends on several inputs](https://www.optionseducation.org/optionsoverview/options-pricing). Nearest strike among qualifying contracts is an executable selection rule, with no demonstrated advantage over other expiry and strike choices.

For a credible test, reconstruct the chain visible at decision time, the underlying and option timestamps, bid and ask sizes, spread, tradability, strike, expiration and costs. Replay contract selection, rejected contracts, trailing logic, expiry handling and forced exits. Separate calls, puts and same-day expiry. For scalp plans, investigate how quickly the frozen delta approximation in [option_strategy.py:163](../backend/option_strategy.py#L163) becomes inaccurate. Until that evidence exists, mark option outcomes experimental.

Aggregate risk limits, a tighter small-account exception, direction-specific put evidence and an overnight event gate would change existing product decisions. They are proposals to revisit, with no settings changed by this review.

## Data and operations

| Finding | Failure to look for | Proposed rule or test |
|---|---|---|
| **Ended bars can be sparse.** [timeframes.py:59](../backend/timeframes.py#L59) records observed and expected minutes separately from elapsed time. [automation_engine.py:152](../backend/automation_engine.py#L152) checks the final five minutes for daily eligibility. | In isolation one minute can produce an ended 1-of-390-minute daily bar. A final print alone says little about the true high, low or volume. Downstream checks can still refuse it. | Distinguish no trades from lost data. Require credible coverage, a valid end and bounded internal gaps. Test a sparse open, mid-session outage, halt and short session. |
| **Time checks do not establish provenance.** [bar_reads.py:182](../backend/bar_reads.py#L182) considers the print timestamp, entry and session, with no explicit delayed-feed flag check in that helper. | A recent timestamp on a delayed or unsuitable source can pass the helper. Actual impact depends on upstream filtering. | Carry source, exchange time, receive time and delay flags through ingestion, bars and exit evaluation. Inject recent timestamps with invalid flags. |
| **Review can outlive the signal.** The general decision age is five minutes. Multiple one-minute bars may close during that period. | Risk, price and settings can be rechecked while the original signal has already reversed. I found no universal requirement to reconfirm it at dispatch. | Compare each decision with the latest completed bar. Expire it on an opposing signal, a new policy version or a horizon-specific deadline. |
| **A temporary refusal can use up the day's state offer.** [signal_core.py:403](../backend/signal_core.py#L403) records the offer before later gates. | A brief quote problem can suppress reviewed state entries until another crossover or session. This changes the tested rule. | Track offered, refused, reviewed, sent and filled separately. Permit bounded retries only for explicitly transient failures. |
| **An interval change can suppress exit inputs.** [automation_engine.py:122](../backend/automation_engine.py#L122) follows the selected interval. [signal_core.py:441](../backend/signal_core.py#L441) requires a matching interval in variant records. | If selection moves on and the old interval stops updating, a held lot loses reversal or regime information. Price and time exits have separate paths. | Pin the original management stream until the lot closes, or prohibit switching while held. Test a switch with a subsequent reversal on the old interval. |
| **Stopping a run may remove a data dependency.** [main.py:84](../backend/main.py#L84), [automation_engine.py:387](../backend/automation_engine.py#L387) and [paper.py:112](../backend/paper.py#L112) assemble subscriptions from several sources. | A remaining Webull paper position may depend on an enabled run or another subscriber. A stopped run with no chart deserves a dedicated test. | Subscribe directly from open, exiting, unresolved and partially filled lots until reconciliation. Verify with no browser and no other position in the symbol. |
| **Receipt time and execution time differ.** The local stock path consumes later observations. | A newly received print may have occurred before submission. Simulated fills can appear available earlier than the order. | Replay out-of-order prints and compare source time, received time and order acceptance time. Preserve separate treatment for explicitly pinned manual fills. |
| **An exit retry is still exposure.** [paper_automation.py:2833](../backend/paper_automation.py#L2833) has retry and escalation logic. | A stuck sale can survive repeated retries or a restart. An unknown broker outcome also makes an immediate replacement dangerous. | Measure time from trigger to confirmed flat, worst adverse move, remaining quantity and unknown-order duration. Inject a lost reply after a successful fill. |

Two distinctions matter throughout. A rule **requesting** a sale does not establish that any shares sold. A process **running** does not establish that it has a fresh market, a reconciled position or permission to act.

## AI and selection

The model boundary is one of the better design choices. Python constrains the action and quantity. A model can still change returns by changing which signals survive, what enters the universe and how long a position stays open. Its economic value requires a comparison that includes the trades it prevents.

| Finding | Why it matters and what to change |
|---|---|
| **Instructions and inputs disagree.** [strategy_selection.py:103](../backend/strategy_selection.py#L103), [ai_router.py:273](../backend/ai_router.py#L273) | The DeepSeek filter strips fields such as `auto_eligible`, `evidence` and `horizon_summary`. A fallback pick can lose `group`. Python still enforces eligibility. Align prompts with the actual sanitized payload and test every provider path using mocks. |
| **A catalyst veto can be advisory.** | The selection check records it, but the normal deterministic entry path does not enforce that label as a global veto. Scanner screening and optional supervision have different authority. Rename it or specify the precise blocking rule. |
| **Two reviewers do not give independent evidence.** [decisions.py:749](../backend/decisions.py#L749) | The same model sees shared evidence and the second role sees the first answer. This invites anchoring. A valid wait can still trigger another call. Compare one pass, blind review and no review on identical opportunities. |
| **Mixed mode overstates the choice.** [paper_automation.py:1660](../backend/paper_automation.py#L1660), [decisions.py:693](../backend/decisions.py#L693) | The reviewed path can prepare multiple facts but set one `allowed_order`, with an option plan ahead of the stock branch. In that case the effective choice is the authorized instrument or declining. Describe the actual choice and record the reason for instrument precedence. |
| **Selection and switching optimize different quantities.** [strategy_selection.py:197](../backend/strategy_selection.py#L197), [standing.py:444](../backend/standing.py#L444) | Return per session held chooses a horizon, yet dollars per trade can favor a slower challenger. Missing fit can also block switches after model failure. Compare both candidates on the same capital, time and cost basis. |
| **Expiration depends on source.** [strategy_selection.py:275](../backend/strategy_selection.py#L275) | AI picks expire by age. Python and manual choices can persist until evidence changes. Display evidence age separately from the time of the choice and define when a refresh is mandatory. |
| **Paused entries can coexist with active AI management.** [target_advisor.py:424](../backend/target_advisor.py#L424), [news_watch.py:87](../backend/news_watch.py#L87) | Automatic selection can enable target advice with entry review off. Pausing does not universally suppress advice or held-news checks. Default intraday and swing stock profiles often lack a target anyway. Show the state of each function separately, while keeping protective exits active. |
| **Stale news can pass the prefilter.** [news.py:565](../backend/news.py#L565) | Recent individual headlines are allowed from a stale result set. A newer correction may be absent. Log feed freshness, coverage and publication time. Keep unavailable news distinct from a fresh search that found nothing. |
| **Scanner selection changes the sample.** [quick_scanner.py](../backend/quick_scanner.py), [scanner_membership.py](../backend/scanner_membership.py) | Testing only eventual additions ignores rejected candidates and information available at selection time. Preserve every historical universe snapshot and the actual admission timestamp. Compare a frozen universe with the evolving one. |
| **Cost caps change behavior.** [ai_router.py:127](../backend/ai_router.py#L127) | A cap, circuit breaker or slow provider can shift the mix of trades later in the day. Report opportunities foregone by cause and time of day. Keep deterministic exits independent of these outages. |

### How to measure the AI contribution

Capture the same eligible opportunity once, before any model sees it. Record the inputs available then, model and prompt versions, sanitized decision, completion time, price movement during review and refusal reason. Never put credentials or private account identifiers in those records.

Run isolated simulated portfolios for Python alone, selection alone, entry review alone, held-position advice alone and the full stack. Include a delayed Python control to separate the effect of waiting from the model's judgment. Each portfolio gets its own cash, position slots and risk limits. A skipped winner can free cash for a later winner, so simply summing rejected trades gives the wrong answer.

Compare after-cost return, drawdown, turnover, rejection rate, missed profitable trades, avoided losses, latency and model spend. Report the distribution of paired daily differences. Keep the same provider routing throughout. Use recorded or mocked responses for tests and never send a duplicate order.

## Alternative paths

These **48 alternatives** are choices to investigate. Some conflict with each other. Others can be combined. The final column gives a way to challenge each idea before adopting it. None authorizes real-money execution.

### A. What should the product do?

| # | Path | Potential benefit | Cost or failure mode | First comparison |
|---|---|---|---|---|
| 01 | Keep broad automation and repair the defects in place | Preserves the most existing functionality | Interactions remain difficult to attribute | Measure unexplained replay differences before and after each repair |
| 02 | Narrow to one liquid stock or ETF, one interval, one rule | Easiest end-to-end audit | A single symbol can mislead | Freeze it, then test on untouched symbols without retuning |
| 03 | Operate as a signal and explanation service | Removes automatic entry authority | Human selection and delay create a new strategy | Compare every alert with actual simulated decisions |
| 04 | Automate exits only for explicitly adopted lots | Focuses on discipline and ownership | Entry quality remains unknown | Pair identical human entries with fixed and discretionary exits |
| 05 | Run a research lab with no order submission | Frees effort for evidence quality | Loses broker behavior observations | Count hypotheses rejected before implementation |
| 06 | Use periodic portfolio rebalancing as the core | Fewer timing decisions and less turnover | Different objective, longer market exposure | Compare drawdown and net returns at equal capital over a full cycle |

### B. Where could returns come from?

| # | Path | Potential benefit | Cost or failure mode | First comparison |
|---|---|---|---|---|
| 07 | One fixed trend-following rule | Transparent baseline with few choices | Repeated losses in sideways markets | Compare against buy-and-hold at similar exposure |
| 08 | Mean reversion restricted to liquid instruments | Tests a distinct price behavior | Strong trends can sustain losses | Separate ordinary and extreme down days |
| 09 | Trade only opening-range breakouts | Concentrates research on a defined window | Opening spreads and false breakouts matter more | Replay open quotes, delays and failed breakouts |
| 10 | Cross-sectional relative strength | Allocates scarce cash to relative leaders | Sector crowding and rotation costs | Compare with equal-weight holdings in the same point-in-time universe |
| 11 | Market-wide trend filter followed by stock signals | May reduce common downside exposure | Can miss sharp rebounds | Measure avoided losses and missed rebounds separately |
| 12 | Event-driven watchlist with deterministic confirmation | Concentrates attention on fresh information | Late headlines and price gaps | Replay using actual receipt times and an unchanged control list |

### C. How should the system choose a strategy?

| # | Path | Potential benefit | Cost or failure mode | First comparison |
|---|---|---|---|---|
| 13 | Freeze settings for a quarter | Cleaner attribution and fewer switches | Slow reaction to changing markets | Compare with the same candidates reselected daily |
| 14 | Refit on a fixed rolling schedule | Adapts to structural change | Can chase short-term noise | Test several predetermined cadences on untouched periods |
| 15 | Require a stable neighborhood of settings | Avoids isolated parameter peaks | Can discard a genuine narrow effect | Perturb parameters and measure out-of-sample degradation |
| 16 | Pool settings across symbols | More observations per decision | Masks instrument-specific behavior | Hold out complete symbols during development |
| 17 | Allocate separate simulated budgets to independent strategies | Preserves attribution when signals disagree | Cash fragmentation and conflicting orders | Compare with vote-based selection under one total risk limit |
| 18 | Let cash win whenever evidence is weak | Reduces forced activity | May rarely trade and miss recoveries | Report time in cash, opportunity cost and drawdown |

### D. How should evidence be produced?

| # | Path | Potential benefit | Cost or failure mode | First comparison |
|---|---|---|---|---|
| 19 | Share one deterministic decision function across replay and paper | Prevents rule drift | Shared bugs can survive in both modes | Add independently calculated examples for every exit reason |
| 20 | Record and replay market, decision and broker events | Reproduces timing and order races | Storage and replay complexity | Reproduce a full paper day and locate the first difference |
| 21 | Retain bar tests with pessimistic and optimistic fill bounds | Fast screening when quotes are missing | Wide bounds can make results inconclusive | Find candidates whose ranking reverses across assumptions |
| 22 | Nested walk-forward evaluation | Tests the process of selecting the winner | Less data per stage and more compute | Compare outer-period results with published cards |
| 23 | Reserve an untouched final period and freeze the research plan | Limits repeated reuse of outcomes | Feedback comes later | Publish pass criteria internally before opening the period |
| 24 | Replay the full search against randomized controls | Estimates how often the process finds spurious winners | A poor null model gives false comfort | Compare several controls preserving session and volatility structure |

### E. How much should AI do?

| # | Path | Potential benefit | Cost or failure mode | First comparison |
|---|---|---|---|---|
| 25 | Python-only experimental baseline | Removes model latency and variable decisions | Loses contextual filtering | Match every opportunity against current automation |
| 26 | AI operates in shadow mode | Measures vetoes without changing simulated orders | Still costs money and needs clean records | Compare vetoed and accepted paths under identical risk limits |
| 27 | AI chooses strategy only before the session | Removes per-entry review delay | Cannot react to later context | Compare with intraday selection on identical candidates |
| 28 | AI classifies news only | Narrow, inspectable responsibility | False positives can dominate rare events | Check materiality against independently labeled headlines |
| 29 | Use one entry reviewer | Reduces calls and latency | Removes a possible correction step | Measure unique errors caught by the second pass |
| 30 | Collect blind independent judgments from the approved provider | Tests anchoring directly | Shared model errors can persist and spend rises | Compare disagreement and incremental net value with sequential review |

### F. How should orders and exits work?

| # | Path | Potential benefit | Cost or failure mode | First comparison |
|---|---|---|---|---|
| 31 | One shared ADX regime for every intraday family | Restores the historical definition | Can cut trends during temporary weakness | Compare exit reasons and re-entry churn at the same threshold |
| 32 | Remove regime exits entirely | Simplifies the exit policy | Can leave capital tied up in ranges | Compare holding time, downside excursions and net expectancy |
| 33 | Use regime exits only for strategies with a declared regime | Keeps each strategy internally consistent | Adds family-specific validation work | Force unknown and conflicting regimes in replay |
| 34 | Use price protection plus a fixed holding deadline | Easy to reason about and reproduce | Can cut large winners or hold fading trades | Compare against trailing and reversal logic on identical entries |
| 35 | Model broker-native protection where supported | Reduces reliance on continuous local uptime | Partial fills and replacement races still matter | Simulate disconnects and compare protected quantity after each event |
| 36 | Enforce a pre-close sequence of cancel, reconcile, flatten and verify | Reduces late exposure | Earlier cutoff sacrifices trading time | Inject late fills, early closes and missing cancel acknowledgments |

### G. How should portfolio risk be constrained?

| # | Path | Potential benefit | Cost or failure mode | First comparison |
|---|---|---|---|---|
| 37 | Permit one position at a time | Simple exposure and ownership model | One candidate can monopolize the book | Reverse candidate processing order and compare outcomes |
| 38 | Reserve aggregate planned stop risk including pending orders | Makes the combined budget visible | Stop losses can exceed estimates | Simulate simultaneous fills followed by correlated gaps |
| 39 | Size to a portfolio volatility target | Adapts exposure to market conditions | Estimates lag abrupt volatility changes | Compare drawdowns immediately after calm periods |
| 40 | Limit sector, index and factor exposure | Catches concentration across unrelated tickers | Classification can be stale or incomplete | Stress a shared factor shock and compare residual exposure |
| 41 | Reduce new size progressively during drawdowns | Avoids an abrupt transition at the daily halt | Can suppress recovery trades | Replay loss streaks followed by fast reversals |
| 42 | Use separate paper books for manual and automated holdings | Removes ambiguous ownership by construction | Fragments buying power and reporting | Reconcile simultaneous trades in the same ticker across books |

### H. Which instruments and horizons belong?

| # | Path | Potential benefit | Cost or failure mode | First comparison |
|---|---|---|---|---|
| 43 | Stocks only, regular session, flat before close | Avoids expiry and most overnight exposure | Gives up overnight moves | Attribute performance to session and overnight components |
| 44 | Daily swing strategies only | Less sensitivity to seconds of review delay | Larger gap and event exposure | Replay adverse opens with realistic liquidity and event dates |
| 45 | Keep scalps in a separate execution experiment | Makes latency and spread the explicit research questions | Requires higher-quality time-stamped data | Plot expectancy against delay, spread and fill probability |
| 46 | Separate call and put strategies with contract-level evidence | Tests each direction and instrument directly | More data, fewer observations per strategy | Compare each option with its underlying directional control |
| 47 | Exclude same-day expiry, test a fixed expiry and delta range | Makes contract selection more consistent | Fewer qualifying contracts and continued volatility risk | Compare matched signals by expiry, premium and spread |
| 48 | Simulate long options under a full-premium risk budget | Makes maximum premium outlay explicit | Standard contract sizes may rule out nearly all trades | Report rejected trades, utilization and tail losses against stop sizing |

### Three coherent directions

| Direction | Combine these alternatives | Why choose it | Reason to abandon it |
|---|---|---|---|
| **Prove a simple strategy first** | 02, 07, 13, 19, 23, 25, 36, 37, 43 | Fastest way to determine whether the basic process has an observable advantage | After reliable execution and adequate fresh observations, the simple policy adds no value over the benchmark |
| **Keep the adaptive strategy platform** | 14, 15, 18, 20, 22, 26, 38, 40, 45 | Preserves the broader vision while measuring the value of each layer | Added complexity repeatedly costs more than it contributes or cannot be replayed |
| **Build a decision-support workstation** | 03, 04, 21, 28, 34, 42, 46 | Prioritizes explanations, explicit ownership and disciplined management | Manual decisions cannot be recorded consistently enough to evaluate the workflow |

I would start with the first direction as a controlled experiment and keep the existing adaptive system as a challenger. A negative result is useful. It prevents months of tuning a component whose value has never been isolated.

## Decision plan

### First, prevent misleading outcomes

1. Decide lot ownership and update the tests that encode whole-book selling. Isolate manual and automated holdings until that decision is explicit.
2. Reconcile outstanding buys before flattening. Keep unresolved option exits visible. Distinguish estimated marks from actual fills in results.
3. Define the protection and kill behavior for every partially filled state. Keep both live locks in place.
4. Correct the published trade count, require interval-specific evidence and choose one regime definition. Requalify all affected cards under a new rules version.

### Next, make disagreement observable

Construct one synthetic session with a sparse candle, an entry near the cutoff, a partial fill, an adverse move, a stale quote, a delayed review and a lost broker acknowledgment. Feed the same event sequence to historical and paper decision logic. Record the first differing event and its cause.

| Record at each stage | Require agreement on |
|---|---|
| Market observations | Source quality, event and receipt times, observed minutes, bar boundaries |
| Signal | Strategy, settings, interval, warm-up, state, edge, regime and eligibility |
| Proposal | Direction, owner, quantity, available cash, risk reservation and deadline |
| Review | Original evidence, elapsed time, verdict, invalidation and final reason |
| Execution | Ticket identity, submitted and filled quantities, fees, stop basis, outstanding balance |
| Exit | Trigger, timestamp, price source, protected shares, remaining shares and terminal state |

Run two comparisons. First supply identical fills so any decision differences are attributable to code. Then let each venue model its own fills and explain the remaining differences through observed execution behavior. Require zero unexplained discrepancies in deterministic decisions before comparing profit.

### Finally, test performance

- Freeze a baseline and a challenger in advance. Pick a primary outcome and minimum useful improvement before inspecting the results. Include a realistic cost increase and delayed execution case.
- Replay the full portfolio on time-ordered data. Report net P&L, cost drag, profit factor, expectancy in dollars and initial-risk units, maximum drawdown, Sharpe, Sortino, turnover, exposure, worst day, time underwater and unresolved orders. State how partial exits count toward trades.
- Run paired paper observations across different market conditions. Attribute differences to signal choice, timing, sizing, rejection, fill quality, exits and model costs. Report sample size and uncertainty even if the result is inconclusive.
- Demand separate evidence for the restricted live policy. The project requirements for several weeks of satisfactory paper results, server-side daily loss and position limits, a tested kill switch and explicit activation approval remain in force. This review does not clear those gates.

### What would make me reject the whole algorithm?

If apparent returns disappear under plausible execution costs, depend on a handful of days, fail to beat a similarly exposed simple alternative, or require repeated changes after every holdout, I would stop expanding the trading rules. If the simple baseline survives but the adaptive version fails, retire the layers that lose the comparison. If neither survives, the research, risk and monitoring tools still have value as a workstation.

## Review limits

The original review covered the supplied walkthrough and backend paths for data ingestion, candles, indicators, research, scorecards, selection, scanners, model routing, sizing, standing runs, paper accounting, Webull paper execution, recovery, exits and disabled live automation. It included relevant regression tests as source evidence. The [architecture guide](design-pipeline.md) provides broader context.

- **Static checks.** All 219 backend Python files at the reviewed checkout, including tests, parsed successfully. Parsing measures syntax coverage. It does not prove every branch correct.
- **Isolated checks.** The original review compared raw signals and exercised selected decisions with synthetic inputs, in-memory data and simulated execution. The reported observations are retained here. The original read-only review did not save an executable reproduction suite. Recreate the cases as permanent regression tests before relying on their exact numbers.
- **Unmeasured.** Historical profitability after correcting the discrepancies, actual broker fill quality, live failure frequency, provider latency, scanner contribution and incremental AI returns remain unknown. No claim of profitability or loss follows from this review.
- **Boundaries.** No live database, broker order, paid model call or running service was needed. No full test suite was run for the review. This document changes no implementation, approval or risk setting. File and line references point into the reviewed checkout and may drift in later revisions.
