# Design pipeline and data flow

## AI providers and Tier-2 routing (schema v10)

`backend/ai_router.py` routes the asynchronous model tasks. DeepSeek uses the OpenAI-compatible endpoint with `DEEPSEEK_API_KEY`. The order-authorizing analyst and reviewer, strategy recommender, and Analyzer use OpenAI. Python owns execution gates and position management.

| Task | Default | Fallback | Used by |
| --- | --- | --- | --- |
| `scanner_screen` | DeepSeek fast | OpenAI `gpt-4.1-mini` | Optional opening-order pre-screen |
| `news_relevance` | DeepSeek fast | OpenAI Decisions API | News relevance judgment |
| `chat_agent` | DeepSeek fast | OpenAI `gpt-4.1-mini` | Typed chart chat |
| `strategy_check` | DeepSeek fast | OpenAI `gpt-4.1-mini` | Task E integration |
| `strategy_pick` | OpenAI reasoning model | DeepSeek pro | Task E integration |
| `rapid_scan` | DeepSeek fast | Python ranking | Watchlist scanner (reuses cached labels when non-manual scan inputs are unchanged) |
| `profit_target` | OpenAI `gpt-4.1-mini` | None (deterministic skip) | Out-of-band bounded profit-target advisor (`backend/target_advisor.py`) |

DeepSeek model defaults are `deepseek-flash` and `deepseek-v4-pro`. Override them with `BULLWARD_DEEPSEEK_MODEL_FAST` and `BULLWARD_DEEPSEEK_MODEL_PRO`. The router disables DeepSeek thinking and rejects length-truncated structured replies. Each provider attempt has a single deadline. The synchronous bridge runs on a background event loop and rejects calls from an event-loop thread. `backend/scanner.py` caches `scanner_screen` results for 300 s (bounded 256 entries, keyed on completed `candle_timestamp` and compact payload), `backend/strategy_selection.py` deduplicates scheduled checks via context fingerprints (`skip_if_unchanged`), and `backend/quick_scanner.py` skips duplicate non-manual DeepSeek calls when bars, scores, and news digests are unchanged.

- The daily cap defaults to $5, configurable in AI providers or via `BULLWARD_AI_DAILY_CAP_USD`. A short SQLite transaction checks settled usage and outstanding reservations before each routed attempt. Chat reserves each SDK request separately. Reconciliation records completed requests, including rejected replies and partial chat runs. It uses a conservative request bound when usage is unavailable and leaves a durable reservation if a write still fails after retries. In-memory accounting requires explicit test configuration.
- Schema v10 stores routing settings in `ai_provider_settings`, reservations in `ai_spend_reservations`, and calls, tokens and estimated spend in `ai_usage_daily`, grouped by UTC day, provider and task. Reservations use peak cache-miss rates. Recorded estimates use the applicable time window, with weekday peak pricing during Chinese public holidays as a conservative estimate. Flash output costs $1.20 peak and $0.60 off-peak per million tokens. Pro output costs $3.96 and $1.98, respectively. `BULLWARD_AI_PRICES` accepts per-model input and output overrides. [DeepSeek model prices](https://api-docs.deepseek.com/quick_start/pricing/)
- Authentication and balance failures open the provider breaker for 30 minutes. Transient failures start at 15 seconds and back off to 10 minutes. Breaker generations fence late completions. After a DeepSeek balance failure, one half-open request probes the balance before paid traffic resumes.
- DeepSeek task payloads and chart tools use field allowlists. Chat history and user text pass through identifier, email and configured-secret redaction. DeepSeek chat uses text and selected chart statistics. The OpenAI fallback can use the chart PNG. Chart assessment stays on the existing OpenAI decision workflow and is cached within a chat request.
- `GET /api/ai/providers` shows routing and estimated spend. `PUT /api/ai/providers` changes routing or the daily cap. `GET /api/ai/providers/health` checks DeepSeek model access and balance and reports OpenAI key presence. Health responses are cached for 60 seconds and exclude credentials.

## Chart chat and manual analysis (Prompt 79 D2)

- `ChartAgentChat.vue` sends the current portfolio and ticker with a bounded transcript. A chart toggle controls whether `chartCapture.js` freezes a completed candle and attaches its PNG. Cancel stops waiting in the browser. Retry uses the same request ID to reattach to the in-progress or completed result for up to 15 minutes. A provider call already accepted can finish and incur charges. The router includes the answering model, fallback reason, and estimated cost when usage is available. The existing exact `/risk` commands still bypass model routing. Model tools remain read-only.
- Answers pass through `chatMarkdown.js` into Vue text nodes and whitelisted elements. Links accept absolute HTTP(S) URLs, and ticker links use locally validated symbols. The browser retains a draft and up to 20 conversations per profile. Provider settings and context-aware follow-ups are available from the drawer.
- `ChartDecision.vue` uses the existing snapshot and decision endpoints. Step timing reflects browser-observable phases and reports analyst and reviewer as one request. The compact card uses returned choices, probability, verdict, evidence and timestamps, while the detailed responses remain expandable. Recent assessment summaries are bounded by ticker, profile and live/replay mode. Earlier records use the saved decision endpoint. **Discuss in chat** inserts a plain-text summary as conversation context without making a model call or adding chart evidence.

## Durable local services (Prompt 76)

`python -m scripts.services start` is the supported workstation entry point. It resolves the checkout from the module, prepends `.bullward-local/python` to `PYTHONPATH`, starts FastAPI before Vite, and waits for the backend health route before exposing the frontend. On Linux with a systemd user manager each server runs as a transient systemd user service (`bullward-backend-8001.service`, `bullward-frontend-5175.service`; `Restart=on-failure`, so a crashed server comes back in a few seconds; inspect with `systemctl --user status bullward-backend-8001` or `journalctl --user -u bullward-backend-8001`). Only configuration variables (`INVEST_*`, `BULLWARD_*`, `VITE_*`, `WEBULL_OPENAPI_*`, `PATH`, `PYTHONPATH`, locale) are passed into the unit; keys stay in `.env`. Elsewhere, or with `BULLWARD_SERVICES_SYSTEMD=0`, both run as detached processes in their own session. The service matters because Orca runs each chat under `orca-provider-exec`, a child subreaper: every orphaned descendant of a chat, whatever its session or cgroup, is re-parented to it and killed when the chat ends (a separate `systemd-run --scope` did not help, Prompt 78). A systemd service is parented by the user manager, outside that tree. They keep logs plus pid/command metadata under the ignored `.bullward-local/` directory. `status`, `restart`, and `stop` use the same metadata; stop refuses a reused or mismatched pid. Startup recognizes an already healthy Bullward service, rejects unrelated port owners before starting either missing service, and passes existing `INVEST_*` settings through while setting the selected live-feed mode and Vite API target.

The browser remains a stateless control surface. Its server telemetry and chart socket retry after backend interruption. Optional fill and presence polling use short browser-storage leases so hidden or duplicate tabs do not multiply the same requests; a visible tab takes over when a lease expires. SQLite remains WAL-backed and server-side automation continues independently of tabs.

The Webull SDK stream is opt-in and cannot initialize its own token. Bullward pins the SDK token path to `.bullward-local/webull-openapi/token.txt`, requires a locally verified `NORMAL` token before constructing a stream, injects that token, and bypasses the vendor initializer that otherwise calls `/auth/tokens/create`. Only the explicitly invoked `python -m scripts.verify_webull` flow creates/checks a token and warns before it triggers Webull phone approval.

## Linked portfolio and options (Prompt 59)

The linked portfolio uses Webull balances, positions and order status. A separate ticket ledger keeps sandbox submissions out of the local stock fill loop. Each attempt previews against the fixed sandbox host, checks the current account and records a unique client ID before submission. A timeout stays unconfirmed. Polling reconciles by ID. A stop cannot recall an order already sent.

Options replace shares for that OpenAI run. The candidate uses a nearby standard contract beyond today, with a positive bid and ask. An up cross can open a call, a down cross a put. An opposite holding exits first. The analyst sees the portfolio, quote delay and premium and can abstain. The reviewer and chart agreement checks remain mandatory. Risk changes entry quantity and the venue checks available cash or holdings. Local fills use the quoted side within the limit and update cash and basis atomically. Webull controls its own fills.

## Assistant access and risk controls (Prompt 58)

The automation selector and explicit chat commands share one risk setting per paper portfolio. Automated entries size from it. The selector checks local origin and portfolio ownership. Profiles remain local organizational boundaries.

Typed chat shares a server prompt and read-only lookups. The app supplies the profile and book. A model may name another portfolio within that profile. Results distinguish recorded and imported marks from fresh Webull queries. Typed chat receives a frozen chart when available (as data on DeepSeek, as an image on the OpenAI fallback; Prompt 78). Gemini Live voice is no longer mounted in the chat (see AI providers above). The browser retains recent transcripts. No model tool writes orders or settings.

## Trade Analyzer modes and history recovery

`POST /api/analyze` accepts an explicit `mode` (`"portfolio"`, default, or `"stock_only"`). In `stock_only`, `backend/analyzer.py` skips `sources.account` entirely, omits portfolio/sizing/exposure context from the OpenAI payload, cache keys, and response, and keeps market-data, spread, and option-contract checks intact while preserving authentication and portfolio isolation on protected accounts. History loading in `_default_bars` stays cache-first and performs bounded, coalesced Schwab recovery (`HISTORY_RECOVERY_TIMEOUT_SECONDS = 6.0` s) when cached bars are missing or stale (`history_is_stale`), flagging stale bars instead of emitting bogus ATR extension flaws. Responses include a structured `assessment` block separating **Market**, **Portfolio**, and **Data availability** with a primary reason, what would change the verdict, and a retry hint (`retry_helps`); retries skip paid OpenAI calls when required market data stays unrecovered. `Analyzer.vue` / `AnalyzerResult.vue` expose a visible `My portfolio` / `Stock only` selector, immediately clear stale results and abort/ignore late responses on mode or symbol changes without mutating the globally selected portfolio.

## Automation strategy selection (Prompt 78; refined into One Auto experience)

The Paper Trade automation desk exposes one Auto setup (no strategy dropdown, no Short/Long inputs, and no "Start saved fixed strategy" button). The live chart's `PaperAutomation.vue` panel links to Paper Trade automation rather than offering a separate live OpenAI + SMA start, while Replay retains its deterministic SMA crossover simulator. New starts send `selection: "auto"`; Tier 2 picks one to three strategies per ticker (`backend/strategy_selection.py`) and Tier 1 trades them. Older fixed-strategy runs still load and display through the API for backward compatibility.

**Candidates, style groups, and experimental quarantine (Python).** Automatic recommendations evaluate only validated registry strategies (`sma`, `ema`, `rsi`, `macd`, `vwap`, `orb`, `adx`, `rsi_reversion` and the combinations `RSI+EMA+VWAP`, `MACD+RSI`, `ORB+VWAP`, `RSI+ADX`, `EMA+MACD+ADX`). `sweep.family_variants` adapts ORB `opening_bars` to the interval (`1m`: 15/30, `5m`: 3/6, `15m`: 2/4, `1h`: 1/2). Unvalidated research indicators (`donchian_breakout`, `keltner_breakout`, `volume_trend`, `bb_reversion`) live in `indicators.EXPERIMENTAL_SIGNAL_REGISTRY` and are excluded from automatic recommendations and default sweeps unless opted in (`allow_experimental=True`). `strategy_selection._diversified_top` prefers passing candidates from distinct style groups (`indicators.STRATEGY_GROUPS`, e.g., avoiding duplicating `ema` + `sma` in `trend_ma` when orthogonal passing groups exist). Selection records carry horizon-based expiry (`SELECTION_MAX_AGE` / `is_expired`) that blocks stale entries without ever blocking exits.

**Risk profiles and Tier-1 entry/exit rules (`backend/risk.py`, `backend/exits.py`).** `risk.RISK_PROFILES` maps `conservative`, `balanced`, and `aggressive` onto deterministic entry, sizing, and exit rules within hard limits: `conservative` risks 0.5% (max 15% per position, max 3 open positions), requires no opposing active peer and primary/multi-group confirmation, and applies tighter profit protection (`0.85x` break-even R, `0.90x` trail/target ATR via `exits.risk_adjusted_profile`); `balanced` risks 1% (max 20%/pos, max 5 positions), blocks opposing peer states, and keeps `1.0x` exit rules; `aggressive` risks 1.5% (max 20%/pos, max 5 positions) and allows complementary entries unless directly conflicted while preserving baseline `1.0x` hard-stop, break-even, trailing, and time limits. Hard stops, liquidity gates, and mandatory/0DTE flatten times are never loosened.

**Bounded AI take-profit adjustments (`backend/exits.py`, `backend/target_advisor.py`).** An out-of-band Tier-2 supervisor (`TargetSupervisor`) reviews open positions on changed context fingerprints via OpenAI `profit_target` (scrubbed numeric payload, no account IDs/keys). `exits.apply_target_adjustment` enforces single-step ATR limits, cumulative outward/inward limits, frequency caps, cooldowns, executable profit floors, and anti-goalpost-moving rules (max 1 outward extension; outward moves locked once price reaches 75–80% of target distance). Protective stops and mandatory cutoffs are immutable, and every adjustment is recorded in an audit trail (`target_adjustments`) persisted via optimistic CAS on `automation_positions`.

**AI layer.** `ai_router.ask_json("strategy_check")` (DeepSeek first, OpenAI fallback) scores every candidate's fit 0–1 with a reason, plus regime and catalyst. `ask_json("strategy_pick")` (OpenAI first, DeepSeek fallback) picks 1–3 from the PASSING shortlist (top six by fit). Python validates both: unknown names are dropped, only passing candidates with fit ≥ 0.5 can be active, and the AI never changes params (scorecard params only). The router is imported lazily; when it is missing, has no keys or fails, the deterministic pick (best passing scorecards by the recommendation ranking, at most three) is used and the source is shown as "Deterministic fallback".

**Nothing passing.** A ticker with no passing candidate is watch-only (`awaiting_confirmation`) with one proposal: the best failing scorecard, else the AI's top fit or EMA when untested. The owner can confirm the proposal before start (the red banner's checkbox sends `confirmed: {symbol: strategy}`) or on the live run (Confirm…). Only the current proposal can be confirmed. An owner-confirmed set persists until a passing set appears. Starts never return 409. Untested tickers get an "Evaluate these tickers (cached history)" action that runs the recommendations refresh on local bars only (`fetch: false`).

**Cadence.** At start (cached AI preview if the owner pressed Check with AI within 20 minutes, else deterministic, read before the write transaction), then the engine's `SelectionSupervisor` checks each ticker in the background about every 30 minutes (`BULLWARD_SELECTION_RECHECK_MINUTES`, clamped 10–240), on Re-check now and after a start. The pick call is repeated only when the top shortlist changed or the last pick is over an hour old. At most two selections run at once, each call has a 45 s timeout, and no lock is held across a model call. Estimated AI calls per hour are shown before start.

The AI check can use recent numeric scanner statistics from the portfolio owner's profile as advisory context. The profile is resolved on the server and stays local. Background selection checks membership in `run_symbols` before model calls and again before saving a result. Scanner membership reconciliation waits while the run is paused and ignores scans that began before it resumed.

**Storage (schema v12, startup migration only).** `strategy_selections` keeps one row per decision (run, symbol, horizon, interval, chosen_at, since, trigger start/schedule/owner/confirm, status, source ai/deterministic/owner, changed, active and proposal JSON, check and pick provider/model, fallback, estimated cost, regime, catalyst, rationale, candidates, features, error), indexed by (run, symbol, chosen_at). `automation_run_settings` gains `selection` and `ai_review`; `automation_positions` gains `entry_strategy` and `entry_params`. The active set is cached in memory (`_ACTIVE`); a cache miss reads one indexed row, so a restart resumes the last selection.

**Tier 1 semantics.** An auto run claims one job per (book, `auto-select-v1`, symbol, interval, candle) and evaluates every active strategy plus the entry strategy of each open position in that claim, with no model call. Each strategy keeps its own previous state; a strategy added mid-run is seeded and needs a fresh transition. Rules (`paper_automation.auto_decision`): all edges agree → that direction; any conflict → no entry. For positions whose exit rules allow reversal, an opposite edge from the entry strategy exits even if others disagree; unmanaged held shares sell only on the primary active strategy's down edge and never on a conflict candle. No pyramiding. In options mode a flat down edge can open a put and the conflict rule is symmetric. A selection change never force-closes a position. Frozen facts name the authorising strategy (`facts.authorizing`: direction, strategies, params, label, conflict, exit, selection source and status), and the position records `entry_strategy`/`entry_params`, which the exit-profile context reads.

**AI trade review.** The Python claim freezes the entry instrument, side, symbol or contract code, and maximum quantity before review. Models approve the proposed entry or abstain. Validation and submission enforce the frozen order, with a book-and-ticker fence and fresh risk checks at submission. Managed reversals call the protective exit engine with the exact position ID. Signal state distinguishes variants of the same strategy, so a changed EMA selection can seed while the held position continues to use its saved EMA parameters. Options, the scanner and the supervisor require review. The desk offers a separate action to start a saved fixed strategy with its original parameters.

**Routes** (`backend/selection_routes.py`): `POST /api/automation/selection/preview` (local, portfolio-authorized, deterministic unless the owner uses Check with AI), `GET /api/paper/automation/{run}/selection`, `POST …/selection/recheck` (202) and `POST …/selection/confirm` (enabled, unpaused run with run-write guard). The preview cache is scoped to the database and portfolio. Selection history records the actual fit-filtered shortlist and last pick time. Changed pass-bar or scorecard revisions invalidate cached results, and a newer confirmation supersedes an in-flight recheck. `GET /api/automation/options` keeps its shape and adds a `selection` block.

## Pause, resume and downtime recovery (Prompt 79 E2)

Pause is a durable state of an enabled paper run. Its symbols stay subscribed for exits and data freshness. The entry engine and selection supervisor skip it. Pause rejects pending local automated buys in the same transaction as the state change and serializes with the final Webull entry dispatch. Webull tickets and their protective plan reservations commit together. Reconciliation applies each cumulative fill to the managed position when it is reported, and the poll separately cancels an open remainder. Stops, targets, trails and time exits remain active. The exchange calendar supplies the 0DTE flatten time, including 12:55 ET on a 13:00 session close. New strategy reversal signals depend on candle evaluation, which resumes with the run.

The desk reattaches to the portfolio's enabled run on load. A paused run shows the preserved strategy set, pause time and elapsed time, along with a fresh deterministic feasibility result. The check uses the exchange calendar, recorded bars and Level 1 quotes, option expiry and flatten time, selection and scorecard age, positions, portfolio equity, risk level and linked venue. Outside regular hours, confirmed runs wait for the next open before evaluating entry candles. The default pause-age limits are one missed regular-session open for scalp, two for intraday and five for swing. Override with `BULLWARD_MAX_PAUSED_SESSIONS`, either one number or, for example, `scalp=1,intraday=2,swing=5`. A 10% equity move is flagged. Coverage compares stored bars against up to two hours of expected regular-session minutes. Scorecards older than seven days or strategy selections past the configured re-check window trigger deterministic re-selection and an asynchronous AI re-check.

Local-origin, run-authorized routes under `/api/paper/automation/{run}` expose `POST /pause`, `GET /feasibility`, `POST /resume` and `POST /start-fresh`. Resume recomputes feasibility and refuses a blocked result. Start fresh applies the ordinary start gates to the saved settings and closes the old run when the replacement is created. After resume, the first eligible completed candle seeds all strategy states and no entry can fire until a fresh transition occurs. Paused candles and signals are skipped. The latest decisions panel reads owner and system pause/resume events with elapsed time and the recorded result.

The backend checkpoints its entry-engine heartbeat and portfolio context every 30 seconds. Startup starts the exits and checks active runs before admitting entries when the last heartbeat is at least two minutes old. Runs with recovery errors fail closed for entries while unaffected runs continue. A passing run cancels pending local entries and re-seeds against current bars. The first start with no saved heartbeat establishes a baseline. Pause columns, event history and recovery state extend the same startup migration as strategy selection.

## Scalp option exits and entry exposure (Prompt 83)

A new automated scalp option needs completed underlying ATR and a direction-consistent delta from the gated contract quote. Frozen premium ATR is underlying ATR times absolute delta, in dollars per option share. Stop, target and any trail use the scalp profile's multiples. The premium multiplier of 100 applies when converting per-share risk to dollars per contract. Sizing uses the initial effective stop plus spread allowance. On activation the plan moves to the fill by keeping its absolute price distances. The default profile uses a 1 ATR stop, 1.5 ATR target, breakeven at 1R and no trail. It also flattens on scheduled events and leaves reversal disabled.

The freeze stores the entry-session cutoff and the hold budget in seconds. Twelve bars on a one-minute run means twelve elapsed minutes from the first reported fill, even during a data gap. The session cutoff uses exchange close minus five minutes or the earlier expiry cutoff. A working Webull scalp BUY is eligible for cancellation once its cutoff arrives. The monitor evaluates clock exits independently of a price signal and uses a fresh bid for the new session and hold exits. Older managed scalp options retain their stored price exits and derive the hold budget and session cutoff from their saved run and reservation times.

Live automated entry admission counts occupied and reserved instrument slots across the portfolio, including pending automated orders. It admits up to five positions and limits each new position to 20% of current equity, with a smaller configured size limit still available. The book-and-ticker check and slot count run in the same SQLite write transaction as entry reservation. Local stock fills also recheck notional on the execution price. The approved caps operate across directions and permit correlated positions within those limits. Daily loss accounting remains part of standing automation.

A Webull protective SELL commits its ticket and existing position claim link before dispatch. Partial BUY reports activate protection, and a terminal partial SELL releases only the reported sold units. The latest cumulative SELL quantity survives a later terminal update that omits it. A remainder stays managed by the position's exit plan.

## Import returns and portfolio deletion (Prompt 53)

On the import trading date the comparison starts at CSV market value plus starting cash. Later deposits are subtracted from the change. This measures movement from the exported prices, which can predate upload. The dashboard card uses the owner-selected “Daily” label consistently, while the imported baseline remains the calculation source on that first date. On later trading dates, the normal calculation uses stored regular-session marks. If a baseline is missing, the dashboard shows labeled overall P&L while the daily percentage stays blank.

## Editable dashboard markets (Prompt 74)

The Markets panel reads stock cards from the existing batched quote endpoint: Schwab first and Webull snapshot fallback. It no longer depends on FRED downloads. The browser can save up to twelve stock or paper-portfolio cards in local storage. Stock cards show last price, daily dollar/percent change, provider and quote time; portfolio cards use the latest workspace valuation and daily fields. This preference is device-local and does not alter portfolios or server data.

Deletion requires confirmation in Paper portfolios. A single database transaction checks profile ownership, protects the built-in book and the last book of each profile, and refuses deletion during an active run. It clears watchlist tags and removes that portfolio's positions, funding, automation records and order ledger. Independent chart evidence, chat history, market data and watchlists remain. There is no undo.

## Chat risk and portfolio status (Prompt 52)

Only an explicit current text command changes the selected simulated portfolio's SQLite setting. The backend resolves the portfolio from the stored chart snapshot. It ignores history, voice, chart text and model replies for writes. No provider call is needed to set risk. This local workstation uses portfolio separation, without multi-user authentication.

At each new OpenAI automation candle the backend freezes the policy and sizes with the evidence sent to both roles. Balanced retains configured quantities. Conservative buys one share only when flat. Aggressive triples the configured buy and sell quantities and permits acting with mixed secondary indicators. For both custom levels a partial sale is capped at shares owned. Close still exits the position. None of these settings bypass the crossover, review, timing, cash or position checks. They persist across runs and leave already claimed candles, pending orders, replay and SMA-only trading unchanged.

Workspace polling exposes running and paused symbols by portfolio so each view can display the current state. The automation state and feed health are reported independently. Daily return compares with opening equity adjusted for contributions and retains realized results after the last sale. Overall return divides cumulative gain by contributed capital including imported basis. Unknown baselines have no percentage.

## Live chart holdings and extended hours (Prompt 84)

The stock inspector preserves the regular Webull snapshot and previous close. Outside regular hours, the details endpoint compares a later Schwab trade to the last regular price. The exchange calendar checks the most recent close, including half days. The trade time determines the session label. A quote update alone cannot establish a new trade. These display fields have no role in order routing.

The Live chart sidebar reads the selected portfolio's position details and the active profile's watchlists. It requests up to twelve instruments per page from `GET /api/stocks/tape?viewer=true` every 30 seconds while visible. It uses regular stock snapshots, separate Schwab trade prices and contract-specific quotes. Option rows open the underlying chart and use Eastern calendar dates. Total P&L uses the workspace gain and basis, with a separate portfolio total. Webull's portfolio figure covers open positions.

Sparklines use saved regular minutes for the quote date. Week and month changes use the last session on or before seven and thirty calendar days earlier. The reader looks up the closing minute or cached Schwab daily close by index. Missing history leaves an empty chart or a dash. Until a running backend reloads, the frontend can pair its older stock tape with individual regular snapshots. That fallback lacks contract changes and saved history.

## Chart interaction performance (Prompt 30)

The chart keeps hover updates to one per animation frame and suppresses inspector updates during drag or zoom. Clicks and picker choices can pin the crosshair. Candle lookup uses the sorted timestamps. A shared pager limits the inspector and expanded table to 100 candles per page.

The chart starts with the recent 1,500 candles, prepends older pages when the visible range approaches the left edge, and shifts the logical range to keep the same bars in view. All explicitly loads the full available range. Lightweight Charts can conflate points at subpixel spacing. This changes drawing density only. Full cached history still supplies indicator warm-up and precise candle inspection.

The browser applies tail deltas to candle and volume series. Indicator inputs change on candle close, corrections or settings changes. Identical closed inputs skip requests. Indicator lines append new points when the previous points match and rebuild when a correction changes earlier values.

## Dashboard and manual fills (Prompt 26)

Dashboard owns the home route. Replay restores its session on its own page. The Eastern clock runs independently of the last price. Scheduled sessions use the 2026 exchange calendar and do not detect halts. The latest Webull trade or completed minute close marks AAPL, including extended hours. Change compares with the last available earlier regular session. Overnight belongs to the following trading date. Missing comparisons stay unavailable on Dashboard. Flat portfolios retain the owner's zero-change convention.

Paused manual fills pin a receipt ID. The server validates the current cursor or latest Webull trade inside the ledger transaction, checks cash and holdings, and uses the recorded last price. Full liquidity, no spread, no slippage and zero fees are simplifying assumptions. An existing manual replay order can fill at the current cursor by explicit request. Automated orders and backtests retain their later-price rules. Technical reads local counts and polling outcomes without probing external AI or broker services.

## Webull chart history (Prompt 25)

The signed batch request and the local Webull export importer share one minute validator and SQLite store. Each changed bar keeps its acquisition time. HTTP and WebSocket chart reads prefer completed provider candles over overlapping snapshot minutes. The chart groups by exchange session before aggregating intervals. Overnight crosses midnight. Missing minutes stay empty.

Chart history can be retrospective. Automated decisions restrict versions to those acquired by the decision cutoff. Only actual recorded observations advance replay, backtests and simulated execution. Importing a week of candles cannot manufacture an earlier fill. See [Webull access](webull.md).

## Replay and simulation (Prompt 24)

The backend records Webull (and Schwab-stream) quotes over signed HTTPS; every observation keeps its source. Replay pins the provider, receipt range and highest visible ID. An indexed seek advances to the first observation of the next receipt minute or the final receipt. Candle reconstruction still applies all known updates through that cursor. A pending paper order forces exact receipt stepping. The account cursor in SQLite takes precedence when recovering an interrupted write. The browser remembers only the selection and progress in this tab. Return to Replay to restore the player.

Backtest streams one recording in receipt order. It shares the rolling SMA pair and average-cost fill calculation with the workstation. It uses a separate in-memory account and a stricter fill timestamp rule documented in [backtesting](backtesting.md). The model workflow stays opt-in. The vision analyst and reviewer receive a frozen chart and evidence. Python checks allowed answers, independently computed crossover, cash, shares, expiry and duplicate processing. Chat and speech receive a read-only saved summary and linked outcome. See [Webull access](webull.md).

Earlier prompt sections below describe the implementation at the time. The old replay controls have been superseded.

## Chart flow

```text
Webull/Schwab snapshots or a selected recording in SQLite
  -> regular-session candles -> WebSocket and GET /api/history
  -> Vite /api proxy -> Vue App.vue (loading/error/empty states)
  -> chartData.js (validate, sort, UTC ISO -> Unix seconds)
       +-> candlestick series (price pane)
       +-> histogram series (volume pane, same time scale)
  -> CandleChart.vue (hover/click) <-> inspector and candle table
```

The chart uses a shared time scale for both panes, preserves the API candle timestamps, and displays all dates/times in UTC. Candle selection is also available through keyboard-accessible controls. Chart instances are removed on unmount, pending requests are aborted on cleanup, and chart sizing follows its container. A light neutral surface and restrained green/red chart colors are implementation choices, not user-selected theme preferences.

## Local profiles and paper portfolios (Prompt 23)

SQLite stores profile settings and portfolio metadata. The first workspace read initializes the Default profile and attaches the existing `live` ledger, preserving any orders, fills and valuations. Creating a profile also creates a Default portfolio in the same transaction. Every new portfolio has its own ledger and $1,000 of starting cash. The browser remembers the active local profile and its portfolio selection.

Live orders use each portfolio's existing order and fill path. Live automation pins the portfolio when a run starts and checks that each submitted candle uses the same portfolio. Replay accounts continue to advance with their own observation cursors. The dashboard polls portfolio summaries and displays equity and daily change using the latest recorded price and the start of its Eastern market date. A cash-only portfolio displays 0%.

## Local accounts, onboarding and portfolio switching (Prompt 76)

**Schema v9** (startup migration only, `backend/database.py`): `profile_credentials` (one row per protected profile: case-insensitive unique `login`, 16-byte random salt, `hashlib.scrypt` digest with n=2^14, r=8, p=1, created/updated/last-login times), `auth_sessions` (SHA-256 of a 256-bit random token, profile, created, expires, revoked) and `account_preferences` (one versioned JSON document per profile, `version` 1). Raw passwords and session tokens never reach disk or logs. Existing v8 profiles, portfolios and ledgers are untouched; no profile gets a password by migration.

**Schema v12** (startup migration only): `strategy_selections` plus `automation_run_settings.selection`/`ai_review` and `automation_positions.entry_strategy`/`entry_params`; see Automation strategy selection (Prompt 78).

**API** (`backend/auth.py`, routes in `backend/main.py`): `POST /api/auth/sign-up` (new account with its own Default paper portfolio, or `profile_id` to claim an existing passwordless profile such as Default), `POST /api/auth/sign-in`, `POST /api/auth/sign-out` (revokes the server session, clears the cookie), `GET /api/auth/current` (account and preferences or nulls), `GET|PUT /api/profiles/{id}/preferences`, and read-only `GET /api/profiles/{id}/positions` (every open position of a profile with its portfolio id, name, symbol and type, plus totals; uses the same marks as `/api/workspace` and never scans order or P&L history). The session is an HttpOnly, SameSite=Lax cookie (`bullward_session`, 14 days, path `/`), so every tab and pop-out on the same origin shares it. Failed sign-ins are throttled in memory: five failures per client and login within 60 seconds return 429. Password rule: 10 to 256 characters with at least three of lowercase, uppercase, digit and symbol.

**Authorization (rudimentary)**: a profile with credentials needs a valid session for that same profile on its writes: profile edits, preferences, portfolios (create, rename, fund, delete, risk), watchlists, Webull paper linking, presence, manual paper orders (submit, cancel, replay fill), option tickets, AI close and automation start/stop (resolved from the book or run to its owner). Passwordless profiles keep working without a session, including the Default profile and the SmokeTest fixture. The server-side automation engine runs in-process and is not affected. Known gaps, acceptable only on a single local machine: reads (`/api/workspace`, ledgers, chat lookups) stay open to anyone who can reach the port; some writes are not yet tied to an account (decision logging, chart-agent and voice requests, automation candle and analysis calls, creating a new passwordless profile); there is no TLS (the cookie is not `Secure`); no CSRF token beyond SameSite=Lax and the existing local-origin checks; no email, password reset, password change or account deletion (`TODO(server-auth)` in `auth.py`); throttling resets on restart; anyone on the machine can set a password on a passwordless profile (claim). Moving to a server needs TLS, `Secure` cookies, a CSRF token, authorization on every read, central session storage and rate limits, verified email and reset.

**Frontend**: `?source=signup`, `?source=signin` and `?source=onboarding` are full-screen account pages (`AuthScreen.vue`, `OnboardingWizard.vue`) without the header, ticker tape or chat. Selecting a protected profile that the session does not own shows the same sign-in screen in place of the page, with passwordless profiles offered as alternatives; nothing of that profile renders until sign-in. Sign-up goes straight to onboarding; skipping is remembered per profile in this browser. Profile & accounts shows account facts, sign out, Set a password (claim) for passwordless profiles and the saved preferences with an Edit link. The left menu shows the account state, sign in/out, the active portfolio and a Switch account list. A storage event (`bullward-auth-changed`) makes other tabs re-read the session; profile and portfolio choices follow the same `localStorage` keys across tabs and pop-outs unless the receiving page is busy (order, automation or analysis in flight).

**Onboarding answers** (all optional, saved per account): goals, horizons with a default horizon (scalp, intraday, swing, long-term), experience in stocks, options and algorithmic trading, existing brokerages and whether to link later (no broker call is made), risk tolerance with a default risk per trade (0.1–5%, the engine's limits), instruments, up to 20 preferred tickers (with the existing autocomplete) and AI assistance level. Uses today are deliberately light: Analyzer and Paper Trade automation preselect the default horizon until the user picks one (long-term maps to swing in automation), the tickers can seed a "Getting started" watchlist and become the Dashboard market cards while this browser has no saved card selection, and the risk preference is shown as a hint only. Nothing starts automation, links a broker or changes paper or live execution settings.

**Portfolio switcher** (`PortfolioSwitcher.vue`): one control on the Live chart heading, the order ticket context bar, the left menu, Paper portfolios, Analyzer sizing, Paper Trade automation setup, the Positions panel and automation pop-outs. Its face shows the account type badge (PAPER, WB PAPER with the Webull logo, LIVE reserved for future linked live accounts), symbol, name, value and daily %; a transparent native `<select>` handles keyboard, screen readers and touch, and option text keeps the "symbol name · value · daily %" order. Dashboard portfolio cards and watchlist tags show the same type badge and the current portfolio.

**Positions: All portfolios** is the first option of the Positions panel switcher on Paper Trade automation (and its pop-out). It aggregates every portfolio's `position_details` from the polled workspace (no extra request), shows a portfolio badge per row, totals (market value, open P&L, books with positions) and sorting by value, P&L, symbol or portfolio. Trade selects that row's portfolio and opens its order ticket; View switches the panel back to that single portfolio. The scope is remembered per account in this browser.

## SQLite observation recorder (Prompts 5–6)

The recorder stores the decoded payload as JSON with its original field names and values. The unique key combines source, optional provider event ID, and the canonical JSON. Receipt time is excluded from the unique key so resending the same payload preserves the first receipt. When an event ID establishes a revision, the new row links to the previous row via `revision_of_id`. Source time and receipt time are stored independently for late arrivals, with the row ID available to break ties.

## One-minute candle calculation (Prompt 7)

```text
SQLite observations for one ticker
  -> rows received by the requested time, with known corrections applied
  -> source time order -> UTC minute groups -> OHLC and volume
  -> six-field candle plus separate ended flag
```

`backend/candles.py` reads the store in read-only mode and recalculates on demand. It buckets observations by UTC source minute and sorts by source time, with receipt time and row ID breaking ties. Open and close use the first and last prices. High and low use the extremes. Empty minutes produce no row. The separate `ended` flag turns true at the next minute boundary.

The read includes observations received by the requested time. A late observation is inserted into source-time order on the next calculation and can change an ended candle. A known revision supersedes its linked row as of the revision's receipt. Both versions remain in SQLite. Distinct observations with the same source time stay in the calculation unless a known revision links them.

Volume uses changes in `day_volume` between successive effective observations, assigning each delta to the later observation's minute. An observation in the prior minute can provide the opening baseline. A missing baseline or counter, an intervening empty minute, or a counter decrease makes the affected minute's volume unknown (`null`). A subsequent minute can recover when a valid baseline is available. A reset is observable when the counter drops. Sparse observations may miss a reset that happens between samples.

## Session timeframes and the dashboard (Prompts 7A–8)

```text
Live quote feed -> one always-on SPY feed per FastAPI process (plus on-demand chart feeds) -> SQLite
  -> effective UTC minutes -> Nasdaq regular-session buckets
  -> HTTP history or WebSocket snapshot and changes -> Vue chart, inspector, and table
```

FastAPI owns the subscription for the local dashboard. It stores valid observations before reporting receipt and retries after a timeout or transport failure. The browser socket carries the upstream status independently of its own connection state. Its first message is a history snapshot for the requested symbol and interval. Subsequent messages include changed candles, removed timestamps, the latest source timestamp, and feed status. A new snapshot on reconnect or interval change covers observations recorded while the browser was disconnected.

The history and WebSocket routes both call the same aggregation. One-, five-, fifteen-, and sixty-minute buckets align to the 9:30 a.m. Eastern session open. Daily spans the session and uses the open as its timestamp. The last hourly bucket may be short. Regular sessions use the NASDAQ calendar alias in exchange-calendars, which resolves to the U.S. equity schedule and includes holidays and early closes within the supported date range. The IANA Eastern timezone handles daylight saving time. [Nasdaq equity rules](https://listingcenter.nasdaq.com/assets/RuleBook/Nasdaq/rules/Nasdaq%20Equity%201.html) · [Nasdaq 2026 calendar](https://nasdaqtrader.com/Trader.aspx?id=Calendar)

Each bucket uses the first open, maximum high, minimum low, and last close. The volume sums available minutes when each contributing minute has known volume. Coverage counts and the interval end flag travel beside the six candle fields. An ended interval can still change as late observations and corrections arrive. The source timestamp reports the latest effective observation, which can be outside the regular-session chart.

## Recorded session replay (Prompt 9)

The Replay view lists symbols from SQLite and selects a UTC receipt range. The API reads one observation at a time in `received_at_utc, id` order and fixes the maximum selected row ID on the first step. Rows added later appear in a new run. Each step sends its original source timestamp, recorded receipt timestamp, and the chart as of that receipt and row ID. The one-minute and timeframe calculators are shared with live history. Late observations and revisions change their original candle only once their receipt is reached. Replay uses read-only SQLite connections and the browser never opens a live socket in Replay mode. With the live feed disabled, FastAPI opens no market-data connection and skips initialization of an existing store.

## Indicators and the paper account (Prompts 9A–9D)

Indicator calculations receive the current chart's UTC candles with their completion flags and validated settings. The Python catalog supplies the labels, units and window settings. SMA returns average close in price units, and rolling range returns maximum high minus minimum low in price units. The shared adapter returns a value or a gap at each chart timestamp, including on unfinished candles. The SMA pair compares exact rational averages and carries the prior side across ties. Vue draws the SMA lines and crossover markers and exposes values of saved indicators in the candle inspector. Additional named instances use the same catalog and keep independent settings in SQLite.

Prompt 18 adds one-pass EMA, MACD, Wilder RSI and session VWAP calculations after ordering the candles. The catalog exposes default windows and suggested intervals. Vue combines those rules with the selected interval, the completed count from the existing calculation response and the endpoints of the loaded history. Selecting a type uses the cached catalog. EMA and VWAP share the price pane. MACD and RSI each use a dedicated pane. MACD uses fixed 12/26/9 periods and VWAP uses a session anchor. Fixed settings have an empty public settings object and use the existing SQLite window column's positive placeholder internally. See the [indicator guide](indicator-guide.md) for calculation and coverage conventions.

## Chart range and candle interval (Prompt 19)

Both chart toolbars share a viewport preset and the data interval. The initial preset is one hour with one-minute candles. Wider presets suggest coarser intervals, while All fits the data already loaded at the current interval. The chart finds the first timestamp inside the window and zooms to that bar range. It keeps all loaded bars available for indicators and the inspector. Dragging or zooming suspends automatic range following until the user selects a preset or resets the view.

Live interval changes request the existing WebSocket interval. Replay interval changes pause playback and request the current frame with the existing replay read endpoint, using the preceding observation ID and current observation fence. The paper replay cursor and book stay at the current observation. The candle interval control is locked while replay or automation is busy, during active automation, and for frozen replay pop-outs. Range controls can still zoom those fixed-interval views.

The paper account runs in the observation database. Its live AAPL account and each replay run start at $1,000 with separate orders, fills, and valuations. One Python submission function handles buy, sell, close, hold, and wait. The request ID is unique within an account, and conflicting reuse is rejected. Live matching considers recorded observations after the order's receipt and row ID fence. Replay advances the account with the next server-selected observation, with the cursor, fills, balance, position, and fill P&L committed together. A retry at the same observation is idempotent. Plain replay remains read-only.

Cash and cost basis use decimal arithmetic. A sale deducts its proportional basis, and a full sale removes the remaining basis. Each fill writes a P&L snapshot. The first usable completed one-minute close after the latest account event supplies a valuation, with one saved row per completed candle and no rewrites of historical rows. The candle-end timestamp represents the close price time. The browser displays historical replay accounts separately from the live paper account.

## Completed-candle decisions (Prompt 10)

The server reads market evidence and the paper ledger in one SQLite read transaction. The selected bucket's end time is the receipt cutoff. Replay contributes its selected start, row ceiling, and cursor so a later receipt or revision cannot leak into the snapshot. The position and cash come from the last fill snapshot available by that cutoff, or the starting balance if there was no fill. The snapshot stores the exact candle and SMA series separately from the compact facts sent to the model. It has its own ID and a read endpoint for a reproducible chart.

The local Decisions API sends the frozen facts as JSON to the OpenAI Decisions API with the named choice `paper_action`. Python checks the returned choice against the saved cash, position, and order size. The explanation uses the recorded facts and validation result. SQLite keeps the provider/model, proposal, explanation, validation status, and snapshot reference under the returned local decision ID. Test evidence, missing inputs, provider errors, and account-rule failures never yield an eligible paper order. A valid proposal is evaluated using the snapshot price. Any future execution must recheck the current ledger and next fill price. [OpenAI Decisions API](https://developers.openai.com/api/docs/guides/decisions)

## Chart analysis and review (Prompts 10A and 11)

The dashboard submits the selected candle, interval, active SMA windows, and visible range start. Replay also submits its receipt cursor and account context. The server computes indicators using all eligible history and trims the exported chart to the frozen range through the selected candle. Vue draws that frozen data in a separate chart and uses Lightweight Charts' screenshot API to produce a chart-only PNG. A PNG text chunk carries the snapshot ID. Python checks PNG structure and image data and compares the tag to the saved snapshot before invoking a provider. The database stores the PNG bytes and the API exposes a readback URL. The snapshot tag binds the application's capture flow. The analyst's visual crossover is checked independently against Python's calculated signal. [Lightweight Charts screenshot API](https://tradingview.github.io/lightweight-charts/examples/data/screenshot)

One call per role uses the same saved facts. The chart analyst receives the image in the same message as those facts and returns three named choices. The reviewer receives the same image plus the parsed analyst answers and observed evidence. Each role has a 20-second transport timeout. Results retain each role's questions, named answers, provider, model, status, and response ID. The prototype strategy requires an upward SMA crossover for buy and a downward crossover for sell and close. Python checks strategy, account rules, visual agreement, evidence legibility, and reviewer acceptance before indicating eligibility. It records the result and PNG without placing orders. [OpenAI Decisions request format](https://developers.openai.com/api/reference/resources/decisions/methods/create)

## Portfolio imports and multi-symbol automation (Prompt 50)

Watchlists use the local profile ID as owner. The optional tag must belong to that profile. Only normalized position fields persist. The expanded broker export omits one field before the cost columns on equity rows. The parser realigns those rows and handles the cash sweep separately. Opening cost is value minus reported gain when both are available, then explicit basis or unit cost times quantity. This preserves the displayed dollar gain when quote columns differ slightly. The two exports can have different prices. Use one per portfolio.

Opening positions, initial cash and opening valuations are written together. Imported cost counts toward funding, so only the difference contributes to gain. Opening records establish the first valuation time and the historical share count before the first fill. Newer marks replace import prices. Imports require whole shares and do not reconstruct realized trades.

The automation desk observes regular-session runs. The backend checks membership and deduplicates each account, strategy, symbol, interval and candle. Fixed SMA mode uses the frozen crossover. AI trade review works from a frozen snapshot. Both paths use the shared paper ledger. A new run replaces the prior run for that portfolio. A browser reload reattaches to its saved state, and a paused run needs an explicit Resume.

Fill alerts poll the active profile's recorded fill events in ledger order and watch filled venue tickets. A browser cursor suppresses historical alerts on first use. Opening valuations and rejected orders are excluded. The in-app stack shows three alerts by default, newest first, with elapsed time since display and an expandable overflow count. Sell alerts show the per-fill ledger gain or loss for local equity, or use the prior Webull position basis when a single observed sale explains the change in quantity. Missing or ambiguous basis is shown as unavailable. Desktop delivery requires browser permission and sends the original fill message for each fill. See Local accounts (Prompt 76) for password-protected account behavior.

## Paper pre-screen and watchlist scanner

The optional `scanner_screen` job pre-screen runs after the SQLite candle claim, before model review of openings. A down crossover can open a put. The checked instrument, side and held quantity determine whether an action reduces exposure. Scanner runs route a checked exposure reduction through the existing deterministic job and venue gates without requesting model approval. A scanner sale requires one fixed-plan local position with the same run, book, symbol and instrument. Its recorded entry must still account for the exact ledger quantity and be the last fill for the instrument. Schema v11 records that fill provenance transactionally. The scanner records the position ID and checks it again when the sale fills. Positions with legacy or ambiguous ownership, linked venue positions, and replay positions are skipped by this path. Exit profiles continue to manage their own positions. When mixed mode can reduce an option holding, it takes that reduction before any opening. Missing, stale or mismatched evidence cannot authorize a job.

The independent Dashboard **Watchlist scanner** is a Tier-2 backend task. It scans during regular exchange sessions using the same exchange calendar as the feed. It defaults to five minutes, clamped to 2–30 minutes, and can run manually once per minute. Settings are in **Profile settings › AI providers**. Per profile it deduplicates the six strategy-lab tickers, active automation tickers and watchlist symbols, up to 40 total.

The Python stage uses completed cached five-minute Schwab bars, with cached Webull minutes as a fallback, and recent cached quotes. It computes session change and gap, relative volume, average dollar volume, ATR%, RSI, trend, fresh crossovers, range breakouts, relative strength vs. SPY and spread. `backend/ticker_ranking.py` ranks eligible instruments using liquidity, volume, spreads, volatility, relative strength, catalysts, existing portfolio exposure, and (in options mode) both underlying and option contract liquidity via `risk.OPTION_LIMITS`. It detects canonical overlapping vehicles (`QQQ`/`QQQM`, `SPY`/`VOO`/`IVV`, `GLD`/`GLDM`, sector/leveraged single-stock ETFs) and dynamic multi-session return correlation (`>= 0.90`), selecting the better execution vehicle and recording plain-language selection and exclusion reasons. Candidates with fresh signals or unusual statistics go to `rapid_scan` in groups of 15 with cached triage summaries (reusing prior completed labels when non-manual scan inputs are unchanged). If DeepSeek is unavailable, the Python ranking remains available.

The latest per-ticker results and up to 48 runs per profile live in SQLite. `quick_scanner.latest_scan(symbol)` reads cached results for future strategy integration. **Open chart** navigates to a symbol and **Add to automation** opens the paper desk with that symbol filled in. The user starts the run explicitly.

Dashboard also offers opt-in automatic ticker changes for the selected portfolio's active local Auto paper run (`mode IN ('openai', 'auto')`). Each run starts with this control off. A successful regular-session scan can admit a fresh, non-excluded, non-overlapping symbol from the profile's bounded permitted universe after two distinct qualifying bars, with Python score at least 3 and a validated attention label of at least 0.7 without catalyst, event or high-volatility flags. Overlapping candidates (e.g., `QQQM` when `QQQ` is held or selected) are skipped with recorded exclusion reasons (`exclusions`), and Tier-1 `paper_automation._entry_refusal` also blocks redundant new entries against existing held exposure without ever disabling management or protective exits of open positions. A scanner-added ticker with fresh scores below 2 on three distinct bars can leave after portfolio holdings, pending orders and active automation work are clear. Readmission waits at least 30 minutes. The scanner can manage up to three tickers within the existing 30-ticker run limit. Turning off the control freezes current membership. Restoring run settings uses the owner's original list.

The profile and portfolio endpoint returns the active run ID, opt-in state, current scanner tickers and 24 recent changes. The server fences a settings update with that run ID and fences scan publication with both scan ID and opt-in timestamp. The backend feed and entry engine continue consuming `run_symbols`. Run state exposes `scanner_membership` and a per-symbol `scanner_managed` flag. New symbols use the existing configured strategy and Tier-1 gates. Their first eligible candle must close after admission.

## Retained Gemini voice relay

Chart chat uses a local WebSocket relay. FastAPI authenticates upstream and accepts only microphone bytes after the initial context. An AudioWorklet sends 16 kHz PCM. The browser queues 24 kHz replies, clears playback on interruption and merges transcript fragments into the current local conversation. Voice has no execution tools. Its context reflects session start and can include prior discussion of other charts.

## Live signal parameters and the stock entry gate (Wave 9, schema v8)

A recommended sweep variant starts live with its parameters. `backend/signal_params.py` holds one table (`PARAM_FAMILIES`) of allowed keys per family with type, range and default; the bounds mirror `backtest.PARAM_BOUNDS` and a test enforces it. `normalize` accepts the nested sweep shape or the flat shape, rejects unknown keys and out-of-range values (never clamps), and `to_spec` builds the `indicators.evaluate_strategy` spec with component settings. The start request stores the normalized params in `automation_run_settings.params_json` (schema v8, nullable); a run with params evaluates every candle through `to_spec` (the backtest's rule), also after a restart, and the run payload reports them. Runs without params keep the legacy mode rules.

Every live stock entry (deterministic, reviewed local, and reviewed Webull-routed before any network call) passes `risk.entry_gates(..., limits=risk.STOCK_LIMITS)` on the newest stored Level 1 observation: quote age at most 5 s, no declared delay (`delay`, `delay_minutes` or `delayed`), positive two-sided uncrossed quote, spread caps. A failed or unevaluable gate leaves a `no_order` job with the reasons and never raises. A reviewed SELL for a Webull fixed-plan position claims the position (`exiting`) before routing; the claim is attached to the ticket or released when routing fails, so the exit engine never sends a second SELL. Exit settlement, scale-out, failure, close, reopen, and fresh exit claims clear transient `sizing.exit_dispatch_ref` and `sizing.exit_fill` markers so restart recovery cannot re-attach a previously settled ticket, and partial exits keep `exit_state.remaining_quantity` synchronized with the remaining managed quantity.

## Paper automation (Prompt 12)

Vue identifies newly completed candles while a run is enabled. The manual and automatic chart paths share the frozen-chart renderer and PNG export. The automatic path claims the account, strategy, symbol, interval, and candle in SQLite before creating a snapshot or making a provider call. The claim survives stop and restart. The run freezes the timeframe and SMA windows and scopes replay to the chosen account and recorded observation range.

An automation job links the saved decision, simulator order, and fill. Python applies only a valid decision with readable matching chart evidence and an accepting reviewer. The account, symbol, candle, and timeframe must match. The simulator transaction links the outcome to the existing order, fill, cash, position, and P&L records. Stop and fill checks serialize in SQLite. Stop rejects queued automatic orders and retains a late analysis for inspection. The next-observation fill rules include a five-minute decision age limit and reject a received price whose market timestamp predates the cutoff. A backend restart disables existing runs before feed processing starts.

Constructed snapshots are ineligible in the default database. The fixture runner explicitly enables constructed execution only for a replay account in a separate database. Manual analysis has no execution path. The browser panel reads the saved run and can still show its most recent jobs after reload.

## Decision voice (Prompt 13)

The voice view loads a saved decision by ID. FastAPI reads the decision and its linked automation outcome from the same read-only SQLite transaction. The summary distinguishes the frozen account at the decision cutoff from the cash and shares in the fill's stored P&L event. Manual analyses and other decisions without a linked order or fill report that absence.

After the student starts voice, Vue requests the microphone, creates the WebRTC audio track and event channel, and sends the offer and decision ID to FastAPI. FastAPI builds the session instructions from the saved summary, exchanges SDP with GPT-Live using its environment credential, and returns the answer. The browser applies the answer, plays the remote track, and keeps the same session for follow-up questions. The provider receives the summary as context and has no tools for order execution or fresh market data. End voice stops capture immediately and closes the connection after the provider acknowledges or the timeout elapses. Disconnects and startup failures also release the track and peer.

## Workstation SmokeTest (Prompt 14)

The smoke runner starts the same Vue and FastAPI entry points used for development, with a new SQLite file and browser profile. SQLite stores the deterministic market observations through the normal recorder. The real replay route delivers one observation per browser step. The offline Decisions transport decodes the chart PNG at the outbound request boundary, checks the snapshot tag, symbol and time, and returns scripted answers or a provider error. The test compares the stored PNG digest with what each role received. The fixture routes exist only in the disposable test server.

Window edits update the existing saved indicator by ID. A new decision snapshot freezes the configured partial-sale size alongside the buy size. Earlier snapshots use their saved order size for either side. A close uses the remaining position at submission and verifies that quantity at the fill.

## Future integration flow

```text
                         (planned)
Trader  <---- input and visible results ---->  Vue browser UI
                                                   |
                                      JSON over local HTTP
                                                   v
                                           FastAPI routes
                                                   |
                                                   v
                                  Python application services
                                  /          |             \
                                 v           v              v
                         Schwab API     TradingView     Webull API
                         candidate      candidate       possible
                                 \           |              /
                                  +---- normalized results -+
                                                   |
                                                   v
                                 FastAPI JSON response -> Vue UI
```

AI assistance, options workflows, and automation may be added to Python application services after their user workflows and boundaries are defined. The diagram shows candidates, not current integrations.

## File and component responsibilities

- `frontend/`: Vue app, user inputs, and presentation of research or workflow results. The Vite development server proxies `/api` to FastAPI.
- `backend/`: Python application logic, market history, and FastAPI routes.
- FastAPI: HTTP/JSON boundary between the browser and backend logic.
- `docs/`: setup, architecture, verification records, and decisions.
- `prompts/`: major prompts used to guide project work.
- `handoffs/`: current state and instructions for resuming work.

## What exists today (synced with `main` @ `28b72fe`)

The Vue 3 + Vite workspace (`frontend/src/routes.js`, `EngineStatus.vue`, Lightweight Charts 5.2.1) connects to FastAPI (`backend/main.py`) and centralized SQLite WAL storage (`backend/database.py`) with multi-year `exchange_calendars` session bounds (`backend/timeframes.py`). It supports Webull live/PaperTrade charts, recorded Yahoo/Webull replay, configurable indicators (SMA, EMA, RSI, MACD, VWAP, rolling range), local and Webull-linked paper portfolios, manual/automated stock & option tickets, OpenAI chart analysis, DeepSeek-routed chat and Tier-2 checks with OpenAI fallback (Prompt 78), and retained (unmounted) Gemini Live voice.

See `docs/open-ideas.md` for unbuilt audit items (the older audit is archived), `docs/webull.md` for Webull OpenAPI details, `docs/schwab.md` for Charles Schwab Trader API OAuth configuration, and `docs/user_preferences.md` for owner-stated product goals.

## Open design decisions

- Server-side `TradingEngine` migration (moving execution out of `AutomationDesk.vue`), Webull MQTT/gRPC streaming, and Charles Schwab OPRA + OCO bracket integration.
- Multi-horizon strategy rules (0DTE options, intraday momentum, multi-day swing spreads), NBBO liquidity/spread gates, ATR/risk sizing, and realistic spread/slippage backtesting.

## Chart detail rendering (Prompt 17)

App.vue uses separate expansion state and v-if for crossover history and candle tables, avoiding their DOM/VNode loops while collapsed. Expanded lists scroll within bounded heights. A separate marker visibility prop is applied only to the main chart, default off there; CandleChart defaults it on for existing frozen capture callers. Hiding markers does not alter SMA lines, indicator calculations, numbered capture labels or execution logic.

Local bulk exit counts remaining OpenAI purchases per instrument, charging subsequent sales against those purchases first to preserve manual quantities. Confirmation rechecks the preview, stops the run and queues stock sales or attempts individual option exits at available bids. Results may be partial. Linked accounts lack guaranteed complete purchase attribution and require individual exits.

## Restart context and instrument selection

Restore last settings copies a portfolio's most recent live configuration without starting it. Risk remains a portfolio setting. Each new OpenAI snapshot includes available evidence since the previous run's last processed cutoff for the same portfolio and ticker. The cutoff approximates the start of the gap. Only completed recorded minutes through restart count. Missing history and closed sessions can reduce coverage. Both model roles receive the handoff. Old signals cannot trigger catch-up trades.

The holdings picker groups contracts by underlying. Mixed mode offers the analyst one checked contract candidate alongside share actions. Python validates the selected instrument, quantity, chart and reviewer verdict before routing a single paper action. A missing contract candidate leaves share actions available.

## Historical Demo mode

Settings and the credential sign-in and sign-up screens open Demo mode in place. `Workstation.vue` mounts the Demo desk in place of the normal application. The current browser history entry holds the Demo session capability so a reload can reconnect. Exit deletes the Demo session and returns to the same URL, including a signed-out credential screen, or the authenticated workstation with its existing cookie, profile and portfolio selection.

`backend/demo.py` serves `/api/demo` from process-local memory and a bundled, immutable daily OHLCV fixture. The replay advances aligned sessions for eight symbols in a backend task. The chart only receives bars through the current cursor. Manual fills use the exposed close with 5 basis points of adverse price impact. The 5/20 SMA strategy evaluates prior closes, enters on the next historical open and uses ATR-based risk sizing, intrabar stops and targets, a maximum holding period and end-of-replay liquidation. Both sides of automated fills use the same adverse price adjustment. The fixed daily dataset contains no quotes for computing historical spreads. [Dataset provenance](../backend/demo_data/README.md)

Demo requests omit cookies. Demo has no connection to normal profiles, SQLite, live market data, models or broker routing. Sessions expire after inactivity, are discarded at backend restart and require a single API process or sticky routing.

## Standing paper automation (Prompt 80 G, schema v13)

The existing one-active-run-per-portfolio constraint remains the authority. The regular-session calendar controls lifecycle and next open. `standing.lifecycle_state(run, now=None)` takes the enabled, pause and replay fields and returns `{state, next_open}`. The automation state API also exposes those fields. Overnight waiting does not set an E2 pause timestamp. Normal downtime recovery still applies within a session. The standing supervisor prepares each new session through deterministic feasibility, seeds strategy state, and lets the existing selector perform its pre-open AI check with deterministic fallback.

Portfolio equity is recorded once per session before admitting entries. Local deposits are removed from the equity change. Linked paper uses a recent cached broker snapshot. Defaults are 1%, 2% and 3% daily loss for conservative, balanced and aggressive risk, five reserved or open positions, and 20% maximum single-position exposure. The optional account limit starts off. When configured, it uses the strictest enabled limit and the session baselines of the participating portfolios. A loss latch survives a restart, settings edit, pause/resume, cash contribution and run replacement. Local automated pending buys cancel transactionally and the Webull reconciliation loop cancels unfilled automated buy remainders. Protective exits and partial-fill management stay active. The latch does not liquidate positions.

The desk exposes history, versioned settings, templates and Pause all. Settings edits preserve the run ID and fence stale entry jobs. Each new job records its settings version. Position exit timing can recover the original entry settings, and templates copy the setup to another authorized portfolio through the paper start checks. A live run keeps the same portfolio and venue. The settings history and day rows use bounded indexed reads. Final daily returns use sampled portfolio equity excluding local contributions, and include manual changes in that equity. Realized automation results come from settled exits, including partial settlements. Risk multiples are available when the original stop distance is known. Fees and cost drag remain unavailable where the actual fill source supplies no fee. SPY uses available recorded regular-session bars. Day history does not run Prompt 82 AI review.

Pre-open defaults to a 15-minute lead. A passing intraday selection normally stays active. Rechecks use saved material news and a Python volatility jump of at least twice the median range of the previous 20 completed bars. Two consecutive stop-outs force that strategy out for the session. The default dwell is the rest of the session for scalp and intraday and three opens for swing. The default cap is two discretionary set changes per ticker per session. Replacement needs a challenger to improve expectancy by at least 10% or $0.01, whichever is greater, and fit by at least 0.10. Blocked changes record their reason. These rules apply to the standing supervisor. The historical direct selector keeps its existing caller contract.

### Portfolio automation indicators (Prompt 80 H)

The workspace API returns portfolio summaries for one selected profile. An authenticated session is required to include a credential-protected profile's portfolios. The public local profile directory still supports account selection and sign-in, and passwordless profiles keep their local access. The browser passes its selected profile to the existing workspace refresh. The scoped response carries `automation` on each portfolio, plus `automations_running`, `automations_total`, and `automations_by_state` for that profile.

The summary reads each enabled live run and its subscribed tickers, and uses the standing lifecycle helper for running, waiting and paused states. The shared portfolio badge and native options show that state. The account automation list uses the same summaries for ticker, day P&L and next-open display. Selecting a row attaches the desk to its portfolio. The backend run remains active and continues to own its order and exit state when the user switches books.
