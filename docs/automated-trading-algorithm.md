# Backend automated trading algorithm: what it does and how

Written for another model to review. It describes the code at commit `d3bb88f` (December 2026). All `file:line`
references are to `backend/` at that commit unless a path says otherwise.

**How it was made.** By reading the code, plus one small script that called pure functions (no database, network or
model calls). No tests were run and nothing was traded. Section 12 lists possible problems and says how each was
checked. `docs/design-pipeline.md` is the project's own architecture document; this file was written from the code, so
where the two differ, check the code.

**Suggested review order.** Sections 1 and 2 for the shape, section 12 for the possible problems, then the section behind
any claim you want to challenge.

---

## 1. Summary

The backend runs a paper-trading robot for up to 30 US stock and ETF tickers. For each ticker it repeatedly:

1. picks 1 to 3 rule-based strategies whose historical tests passed a bar (AI helps choose; Python decides what is eligible);
2. checks those strategies on every completed price candle (Python only);
3. when one says "buy", computes the size, stop and limits (Python only);
4. asks an AI analyst and an AI reviewer to approve that exact order or wait (AI may only say no, or choose between a
   stock and an option order that Python has already prepared);
5. re-checks every safety rule and places a paper order (Python only);
6. watches the open position every 2 seconds and sells on a stop, target, time limit or reversal (Python only).

Three facts define the design:

- **AI never creates an order.** Python freezes one authorized order (`allowed_order`). A model can approve it or decline.
- **AI never sits between a stop and its sale.** The exit engine makes no model calls and keeps running if entries,
  AI or the browser fail.
- **No real-money order can be sent in this revision.** Two code constants block it (section 10).

| Tier | What it is | Where | Model calls |
|---|---|---|---|
| Tier 1 | Candles, signals, sizing, gates, orders, exits | `automation_engine.py`, `paper_automation.py`, `signal_core.py`, `risk.py`, `exits.py`, `option_strategy.py`, `venues.py`, `paper.py` | None |
| Tier 2 | Strategy fit and choice, trade review, news judgement, target advice, watchlist ranking | `strategy_selection.py`, `decisions.py`, `scanner.py`, `news.py`, `news_watch.py`, `target_advisor.py`, `quick_scanner.py`, all metered by `ai_router.py` | Yes, asynchronous |

---

## 2. What runs, and when

`main.py:137` (`lifespan`) starts everything in one FastAPI process with one SQLite database (WAL mode):

| Task | Period | Purpose |
|---|---|---|
| `run_exit_engine` (`paper_automation.py:4055`) | 2 s | Manage open positions. Started before the entry engine |
| `EntryEngine.run` (`automation_engine.py:334`) | 2 s (`PASS_SECONDS`, `:37`) | Claim completed candles, schedule AI work |
| `venues.monitor` (`venues.py:759`) | 30 s full poll, 5 s order tracking | Webull paper account sync |
| `standing.supervise` (`standing.py:610`) | 10 s checkpoint | Daily preparation, loss limits, daily metrics |
| `quick_scanner.run` (`quick_scanner.py:619`) | configurable, regular session only | Watchlist ranking |
| `news_watch.run` (`news_watch.py:328`) | 120 s | News on held positions |
| `live_automation.Engine.run` (`live_automation.py:823`) | 2 s | Real-money automation, locked |

The browser only displays state and sends owner commands. Replay (historical playback) is the exception: it is stepped by
the browser.

**Restart.** A heartbeat is stored every 30 s. After more than 2 minutes of downtime (`run_pause.py:74`), a feasibility
check runs, strategy states are re-seeded from current bars, and missed candles are never replayed. If recovery fails,
entries stay blocked while exits keep running.

**Pause.** A paused run claims no candles, makes no AI calls and cancels unfilled buys. Stops, targets and time exits
continue.

---

## 3. From candle to order

### 3.1 Claim a candle
- `active_runs` (`automation_engine.py:53`) lists enabled runs. Tickers with open positions go first, then High, Normal
  and Low owner focus (`universe.py:154`).
- `due_candles` (`:132`) finds completed regular-session candles since the run started or resumed. Intervals: 1m, 5m, 15m,
  1h, 1d. Daily candles are decided just after the next open (`_due_daily`, `:152`).
- `claim_candle` (`paper_automation.py:443`) writes one job per (portfolio, strategy, ticker, interval, candle). The unique
  key makes a candle impossible to decide twice. Candles older than 5 minutes (`MAX_DECISION_AGE`, `paper.py:19`) are skipped.

### 3.2 Freeze the evidence
`create_snapshot` (`decisions.py:310`) stores an immutable snapshot using only data known at the candle's close.

### 3.3 Compute the signal
`evaluate_strategies` (`signal_core.py:334`) evaluates each selected strategy, plus the entry strategy of any open position.
Every strategy returns +1 (bullish), 0 or -1 (bearish).

- An **edge** is a change into +1 or -1.
- **State entry:** strategies chosen from a scorecard may also enter while flat because the state is already +1, since the
  backtest does that. When AI review is on, such an offer is made once per session per strategy (`:396-403`).
- After a restart, resume or timeframe switch, states are recorded but no edge fires on that candle.
- After an exit, the ticker waits one full new bar and at least 5 minutes (`risk.py:172`).

`auto_decision` (`signal_core.py:220`) combines the strategies:
- a held position is never added to;
- up and down on the same candle is a conflict: no entry;
- an active strategy from another style group that is still bearish blocks a buy (mean-reversion entries are exempt from
  trend opposition);
- Conservative risk also needs the primary strategy or two style groups to agree;
- a down signal buys a put when options are on. Shares are never shorted.

### 3.4 Size and authorize
`_finish_enrich` (`paper_automation.py:1638`) computes the size and either sets `facts["allowed_order"]`, the exact action,
instrument, code and maximum quantity, or records why no entry is allowed.

`quantity = floor((equity × risk%) / ((stop distance + slippage) × multiplier))`, then capped by cash and the position
limit (`risk.py:388`, `signal_core.py:490`). The stop distance is an ATR multiple. There are no fixed share counts.

### 3.5 Where the paths split
| Situation | Result |
|---|---|
| No signal, or nothing allowed | `no_order`, and **no model call** |
| Signal, AI review off | Python places the order itself (`_apply_indicator`, `:655`) |
| Signal, AI review on (default for automatic selection) | AI review (section 5.2), at most 4 at a time |

### 3.6 Re-check, then place
After approval, `_apply_saved` (`:773`) requires a valid decision, an `accept` verdict, an exact match with
`allowed_order`, and a decision no older than 5 minutes. It then re-runs the gates and re-sizes on current prices.

The rules are repeated at later points because conditions can change:

| Gate | Where |
|---|---|
| Session, settings version, day prepared, daily loss limit | `standing.py:250` |
| Existing exposure, position count, cooldown, overlap, correlation | `_entry_refusal`, `paper_automation.py:1982` |
| Strategy forced out, selection changed or expired | `_selection_entry_refusal`, `:2072` |
| Too close to the forced exit, or overnight not permitted | `:2600-2650` |
| Fresh, tight, real-time quote; fails closed | `_stock_quote_gate`, `:2164` |
| All of the above again inside the submission transaction | `venues._check_automation_order`, `venues.py:840` |
| Session, loss limit, entry time and position size again at a local fill | `paper._fill`, `paper.py:421` |

**Venues.** A local ledger fills at the next observed trade plus modelled half-spread and slippage
(`paper.py:400`, `costs.py:202`). A linked Webull paper account gets a limit order that is previewed first; an
order with an unknown outcome is never blindly resent.

---

## 4. What regular Python does

### 4.1 Signals (`indicators.py`)
All are standard, deterministic formulas on completed bars.

| Strategy | +1 when | Style group |
|---|---|---|
| `ema_cross`, `sma_cross` | short average is above long average | trend |
| `macd` | histogram is positive | momentum |
| `rsi` | RSI ≥ 55 (default), bearish ≤ 45 | momentum |
| `adx` | trend is strong enough and +DI leads | trend direction |
| `vwap` | close is above the session VWAP | volume flow |
| `orb` | close is above the opening range | breakout |
| `rsi_reversion` | very low short RSI while above a long average (daily) | mean reversion |
| `RSI+EMA+VWAP` | weighted vote of three | mean reversion (as labelled in code) |

`MACD+RSI`, `ORB+VWAP`, `RSI+ADX` and `EMA+MACD+ADX` can run but are not in the sweep, so they have no scorecards and
cannot be selected automatically. Four experimental signals are excluded from automatic use (`:894`).

### 4.2 Evidence: the walk-forward scorecard (`sweep.py`, `backtest.py`, `scorecard.py`, `recommend.py`)
For each ticker, horizon, interval and strategy family:
1. split history into rolling train and test windows;
2. pick the best settings and exit profile on the train window only;
3. run that choice once on the next, unseen test window;
4. join all test windows into one out-of-sample result.

Costs charged: half-spread, slippage, delay and regulatory fees. Entries fill at the next bar's open. If a stop and a
target are both touched in one bar, the stop wins.

| Horizon | Bars | Train / test sessions | Held overnight |
|---|---|---|---|
| Scalp | 1m, 5m | 10/5, 20/10 | No |
| Intraday | 15m, 1h | 40/20, 60/20 | No |
| Swing | 1d | 504/126, about 10 years tested | Only if permitted |

**The bar for automatic use** (`recommend.evidence_of`, `:444`) needs all of these:
- the pass bar (defaults, `scorecard.py:70`): profit after a flat tax, profit factor ≥ 1.3, drawdown ≤ 10%, at least 100
  trades, and more than half the test windows profitable;
- a t-statistic above the best expected by luck from every configuration searched. A full search is 544 configurations,
  which makes that hurdle t ≈ 3.08;
- a better result than SPY scaled to the same volatility;
- a test made under the current simulation rules (`ENGINE_RULES = 3`).

A ticker with no eligible strategy is **watch-only** until the owner confirms one.

### 4.3 Risk levels and limits (`risk.py`)
| | Conservative | Balanced | Aggressive |
|---|---|---|---|
| Risk per trade | 0.5% | 1.0% | 1.5% |
| Largest position | 15% | 20% | 20% |
| Open positions | 3 | 5 | 5 |
| Extra confirmation needed | Yes | No | No |
| Daily loss limit (default) | 1% | 2% | 3% |

- **Daily loss limit:** blocks new entries and cancels pending buys for the rest of the day. It does not sell open positions.
- **Stop-outs:** two in a row force that strategy out for the day (`standing.py:312`).
- **Overlap** (`ticker_ranking.py:21-31`): no second position in the same exposure group (for example two S&P 500 funds) or with
  a return correlation of 0.90 or more. At most 2 positions in one cluster whose daily returns correlate at |r| ≥ 0.70 over
  about one year.
- **Stock spread cap:** 5, 10 or 25 basis points for scalp, intraday and swing. Quote no older than 5 s.
- **Overrides** are clamped to fixed ranges, and liquidity limits can only be tightened (`paper_automation.py:1293`).

### 4.4 Options (`option_strategy.py`)
Long calls or puts only. It chooses the contract nearest the stock price that passes every gate.

| Gate | Normal | Same-day expiry (off by default) |
|---|---|---|
| Spread | ≤ $0.50 and ≤ 10% | ≤ $0.10 and ≤ 5% |
| Volume / open interest | ≥ 100 / ≥ 500 | ≥ 1,000 / ≥ 1,000 |
| Quote age / gap to stock price time | 30 s / 10 s | 5 s / 3 s |
| Default stop / target / trail (of premium) | 35% / 50% / 20% | 25% / 30% / 15% |

Same-day contracts are flattened from 15:30 ET. An opt-in setting lets an account under $6,000 buy one contract worth up to 50%
of equity when normal sizing allows none (`option_strategy.py:137`).

### 4.5 Exits (`exits.py`, `monitor_exits` at `paper_automation.py:3903`)
| Default | Stop | Target | Trail | Break-even | Other |
|---|---|---|---|---|---|
| Scalp | 1.0 ATR | 1.5 ATR | none | after 1R | max 12 bars, flat by close |
| Intraday | 1.5 ATR | none | 2 ATR | after 1R | reversal, regime exit, flat by close |
| Swing | 2.5 ATR | none | 3 ATR | after 1.5R | sell half at 2R, reversal, max 20 bars |

R is the initial risk per share. The scorecard may publish a variant of these profiles.

- **Order of checks** (`exits.py:364`): gap through the stop, stop, partial sale, target, then event, time, reversal, regime and
  maximum hold. A stop only moves in the trade's favour.
- **Session flatten:** 15:55 ET. New entries stop 5 minutes earlier.
- **Prices:** stale, delayed or sandbox quotes never trigger a price exit. Time-based exits still fire without a fresh quote.
- **One sale at a time:** a position moves `open → exiting` atomically. A triggered stop stays triggered, and unfilled sells
  are cancelled and repriced. After 10 failed attempts the position is marked `error`, the owner is alerted, and it keeps
  being retried.

---

## 5. What AI does

### 5.1 Every AI task (`ai_router.py:127`)
| Task | Provider → fallback | When | Can do | Cannot do | If it fails |
|---|---|---|---|---|---|
| `strategy_check` | DeepSeek → OpenAI | Start, pre-open, about every 30 min | Score each strategy's fit 0 to 1; label regime and catalyst | Make a failing strategy eligible | Python ranking is used |
| `strategy_pick` | OpenAI reasoning model → DeepSeek | Shortlist changed, or last pick over 1 h old | Choose 1 to 3 from Python's shortlist | Change settings, stops or sizes | Python ranking is used |
| `trade_review` | OpenAI only | Each Python-authorized entry | Approve or wait | Change side, ticker or quantity | **No order** |
| `news_relevance` | DeepSeek → OpenAI | Before a review, if recent headlines exist | Decide whether news is included | Place or size orders | Decide on prices only |
| `held_news` | DeepSeek → OpenAI | New headlines on a held ticker | Let the stop tighten for 30 min | Loosen a stop or sell directly | No change |
| `profit_target` | OpenAI only | Open position that has a target | Suggest a new target, clamped by Python | Touch stops or time exits | Target unchanged |
| `scanner_screen` | DeepSeek → OpenAI | Scanner runs with a Python signal | Block an entry | Block a sale | No entry |
| `rapid_scan` | DeepSeek only | Watchlist scans | Rank attention; allow a ticker to join an opted-in run | Trade | Python ranking; no additions |

`chat_agent` and `analyzer` use the same router but are not part of the automated loop.

### 5.2 The trade review (`decisions.py:904`)
1. **Analyst:** sees the frozen evidence and chooses between the exact Python order and waiting (or stock versus option, when
   both were prepared).
2. **Reviewer:** sees the evidence and the analyst's answer, and accepts or rejects.
3. **Python** (`_validate`, `:693`) rejects any action other than `allowed_order`.

Both roles are multiple-choice questions to the same OpenAI model (`gpt-6-luna`, `:36`). A timeout, malformed answer,
refusal, spend cap or provider error ends in no order.

### 5.3 Strategy selection (`strategy_selection.py:747`)
1. Python picks the horizon with the best after-tax return per session held (`:197`), if the run uses automatic horizons.
2. Python lists every runnable strategy with its re-scored scorecard (`:347`).
3. AI scores fit. Python keeps eligible strategies with fit ≥ 0.5, at most 6 (`:620`).
4. AI picks 1 to 3. Python drops any name not on the shortlist (`:627`). Settings and exits always come from the scorecard.
5. `switch_policy` (`standing.py:444`) limits churn: at most 2 switches per ticker a day, minimum holding periods, and a
   challenger must beat the current strategy by 10% in expectancy and 0.10 in fit.

The fallback is `_diversified_top` (`:285`): best-ranked eligible strategies, preferring different style groups. The code also
stores what Python alone would have chosen, so the AI's contribution can be measured.

### 5.4 Controls on every model call
- Daily spend cap, $5 by default. The cost is reserved before the call.
- Circuit breakers after repeated failures, a time limit per call, and a strict output schema.
- Emails, account IDs and secrets are removed. DeepSeek also gets a field allow-list (`ai_router.py:256-324`).
- Live-account requests never go to DeepSeek (`route`, `environment="live"`).
- News is treated as untrusted text and never as instructions.

---

## 6. Python and AI side by side

| Question | Decided by |
|---|---|
| Is this strategy good enough to use automatically? | Python |
| Which eligible strategies suit today? | AI, from Python's list |
| Is there a buy signal? | Python |
| How many shares, and where is the stop? | Python |
| Should this buy go ahead? | Python must allow it, then AI may decline |
| When to sell? | Python |
| Can the profit target move? | AI suggests, Python clamps |
| Is this news important? | AI, which can only filter evidence or tighten a stop |

---

## 7. The daily cycle (`standing.py`)
1. From 15 minutes before the open: check feasibility (data, positions, risk, selection), pause the run if it fails, and
   re-select strategies.
2. Record the day's starting equity for the loss limit.
3. During the session: trade, enforce limits, re-check strategies.
4. Before the close: flatten everything that may not be held overnight.
5. Store daily metrics.

Settings are versioned. An order decided under old settings is refused if they changed before the fill.

---

## 8. Tickers and scanning
- A run holds up to 30 tickers (`universe.py:22`).
- `quick_scanner.py` scores a watchlist with Python (signals, breakout, gap, relative volume, ATR, RSI, strength against SPY),
  then asks DeepSeek for an attention score and regime.
- If the owner opts in, at most 3 tickers can join a run by themselves (`scanner_membership.py:12`). Each needs a Python
  score ≥ 3, AI attention ≥ 0.7, no catalyst, no overlap, and two qualifying scans. Joining only makes a ticker eligible for the
  normal pipeline.

---

## 9. What happens when something fails

| Failure | Behaviour |
|---|---|
| AI provider down, slow or over budget | Selection falls back to Python; reviewed entries are skipped; exits continue |
| Quote missing, stale or delayed | No entry. Price exits wait and an alert is raised. Time exits still run |
| Broker reply lost | Order marked unconfirmed. Never resent until the broker's own records settle it |
| Correlation data unreadable | No entry |
| Backend restart | Recovery check, states re-seeded, missed candles skipped |
| Exit keeps failing | `error` status, alert, continued retries |

---

## 10. Real money (locked)
`live_execution.py:51` and `:53` set `LIVE_EXECUTION_ACTIVATION_ALLOWED = False` and
`LIVE_AUTOMATION_ACTIVATION_ALLOWED = False`. While they are false, nothing in that module reaches a broker's order
transport. If they were changed, live automation would still need two `.env` settings, account activation, owner limits,
an arming for each session, a re-arm after restarts, and a released kill switch.

`live_automation.py` is stricter than paper: no AI or news at all, at most 5 tickers, one position at a time, no swing trades,
buys only from 15 minutes after the open until 30 minutes before the close, flat 15 minutes before the close, and 0.25% risk
per trade by default (1% maximum). It uses `recommend.qualified` (`:565`), which also needs evidence at most 7 days old and a
profit from the exact published settings.

---

## 11. Key constants

| Constant | Value | Where |
|---|---|---|
| Entry and exit loops | 2 s | `automation_engine.py:37`, `paper_automation.py:4055` |
| Maximum decision age | 5 min | `paper.py:19` |
| Attempts per candle | 3 | `automation_engine.py:38` |
| Maximum open positions | 5 | `paper_automation.py:1943` |
| Maximum position size | 20% | `paper_automation.py:1944` |
| Selection expiry (AI choices) | 90 min, 4 h, 36 h | `strategy_selection.py:54` |
| Fit floor, shortlist, active | 0.5, 6, 3 | `strategy_selection.py:59-61` |
| Exit attempts before `error` | 10 | `paper_automation.py:2833` |
| Sweep risk per trade | 0.5% | `horizons.py:390` |

---

## 12. Possible problems for the reviewer

**Confirmed** means the behaviour follows directly from the code cited (or was run, where stated). Whether it matters, or is
intended, is for the reviewer. Impact ratings are my judgement, not measurements.

### Backtest and paper trading do not match

**12.1 The regime exit fires in the backtest but not in paper trading, for 7 of 8 intraday strategies. Confirmed by running. High.**
- Every intraday exit profile in the sweep has `regime_exit=True`.
- The backtest computes an ADX(14, 22) regime for every strategy (`sweep.py:239`, `backtest.py:832`), so a "range" regime
  closes the trade.
- Paper trading takes the regime only from an ADX component of the strategy itself (`indicators.py:1099`). For `ema_cross`,
  `sma_cross`, `macd`, `rsi`, `vwap`, `orb` and `RSI+EMA+VWAP` it is always `unknown`, which never exits
  (`signal_core.py:441`, `exits.py:334`).
- For `adx` itself, a variant with threshold 28 uses 28 live but 22 in the backtest.
- Consequence: these intraday scorecards measured a different exit rule from the one that runs. `live_automation.py:775` uses
  the same function, so it would inherit the gap.
- Checked with synthetic range-bound 15m bars: the backtest label was `range`, and those seven strategies gave
  `regime_ok=None`. How much results change was not measured.

**12.2 Evidence is measured at a different size. Confirmed. Medium.** The sweep uses 0.5% risk and allows positions up to 100% of
cash (`horizons.py:390`, `backtest.py:84`; the refresh job passes no overrides, `recommend.py:879`). Paper trading uses 0.5
to 1.5% risk and a 15 to 20% position cap. The 10% drawdown check and the SPY comparison therefore describe a differently
sized account.

**12.3 Stops trail on 1-minute bars live, and on the strategy's own bars in the backtest. Confirmed. Low to medium.** `exit_step`
(`signal_core.py:574`) updates break-even and trailing stops every minute. The backtest updates them once per bar, so a live
stop can tighten and trigger inside a bar where the backtest would hold.

**12.4 Scorecards test one strategy alone. Confirmed. Medium.** Paper trading runs up to three together with opposition and conflict
rules, an AI veto and, for Conservative, changed exits (`exits.py:537`). The combination has no backtest.

**12.5 Options have no evidence of their own. Confirmed. Medium to high if options are used.** Scorecards cover long stock only. Puts rely on
bearish signals that were never scored as entries, and option spreads, time decay and exits are not tested. The code says so
(`sweep.py`, module note 7).

**12.6 A refused offer can use up the day's state entry. Confirmed. Low to medium.** In reviewed runs `offered[variant]` is set
when the signal is computed (`signal_core.py:403`), before the quote, correlation or AI checks. If one of them refuses for a passing
reason, that strategy needs a fresh crossover to be offered again that session.

### AI inputs and use

**12.7 DeepSeek is told to use fields it never receives. Confirmed. Medium.** `CHECK_INSTRUCTIONS` (`strategy_selection.py:103`) says to
weigh `auto_eligible` and `evidence`, but the DeepSeek allow-list removes both (`ai_router.py:273-281`), along with
`horizon_summary`. On the `strategy_pick` fallback it also removes `group`, which `PICK_INSTRUCTIONS` relies on for
diversity. Python still enforces eligibility, so the harm is limited to poorer fit scores.

**12.8 A catalyst "veto" from `strategy_check` blocks nothing. Confirmed. Low to medium.** It is stored and passed to `strategy_pick`, but no
Tier-1 rule reads it. Vetoes block entries only in `scanner_screen` and in supervisor mode, which is off by default.

**12.9 The analyst and reviewer are not independent. Confirmed. Medium.** They are the same model with the same evidence, and the
reviewer sees the analyst's answer. Agreement is weak extra confirmation. The review also has no measured benefit in the
scorecards.

**12.10 The reviewer is called even when the analyst says wait. Confirmed. Low (cost and delay).** `_review_result`
(`decisions.py:749`) always makes the second call once the analyst's answer is valid.

**12.11 The target advisor covers little. Confirmed. Low.** Default intraday and swing stock profiles have no target, so it acts only
on scalps and options. It also runs for automatic-selection runs whose AI review is off (`target_advisor.py:425`).

**12.12 Switching between timeframes uses a different yardstick from choosing them. Confirmed. Low to medium.** The horizon is chosen on
return per session held, because dollars per trade "favours whichever horizon holds longest" (`strategy_selection.py:197`).
`switch_policy` (`standing.py:444`) then compares challenger and incumbent on dollars per trade, also when the timeframe
changes. That makes a move to a longer horizon easier than a move to a shorter one. It also blocks a switch whenever a fit score is
missing, which is the case after an AI failure.

### Statistics and risk

**12.13 The luck hurdle is not a significance test. Confirmed (documented in code). Medium.** By the code's own note, the best of
544 random configurations clears it about 43% of the time (`sweep.py`, `multiple_testing`). The other checks add protection, but no
overall false-positive rate is known. The search is also counted per ticker, not across all tickers in a run.

**12.14 The published settings are the latest fold's choice. Confirmed. Medium.** The pass comes from a rule that re-picks settings each
fold. Paper trading only warns if the published settings lost money in their own folds; `recommend.qualified` refuses them for
live trading.

**12.15 The daily loss limit does not reduce exposure. Confirmed, probably intended. Owner decision.** Open positions keep their own stops.

**12.16 Overrides allow up to 5% risk per trade. Confirmed. Low to medium.** (`paper_automation.py:1298`) The position cap usually binds
first for stocks.

**12.17 The event calendar is empty unless configured. Confirmed. Medium.** `INVEST_EVENT_CALENDAR` defaults to nothing
(`exits.py:506`), so the `event_flatten` exit never fires for earnings or Fed dates by default.

**12.18 Python and owner selections do not expire by age. Confirmed. Low.** `is_expired` (`strategy_selection.py:275`) covers AI
selections only. A change of evidence still invalidates the others.

### Questions I could not settle by reading
1. How much would 12.1 change existing intraday scorecards if the two sides matched, and which side is the intended rule?
2. Does AI review improve paper results compared with taking every Python signal? The stored AI-versus-Python pick comparison
   covers selection only.
3. Do local paper fills (next trade plus modelled friction) match Webull paper fills closely enough to compare?
4. How often does the 5-minute decision limit expire reviewed 1-minute signals?

### What a reviewer should try to break
- Any path that places a buy without `allowed_order`, or with a larger quantity.
- Any path that sells the same shares twice after a lost broker reply (`venues.py:717`, `paper_automation.py:2712-3256`).
- Any case where a stop is touched and the sale waits on a model, a paused run or a failed entry recovery.
- Any look-ahead in `create_snapshot`, `signal_series` or the fold boundaries.
