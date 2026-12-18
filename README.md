# Bullward · Project 4 Invest

### Webull PaperTrade and options

Use **Paper portfolios → Link Webull Paper** to connect the sandbox Individual Cash account once. Its logo, sync time and positions identify the linked portfolio. Selecting it routes orders to Webull PaperTrade. Unlinking removes the local connection and leaves the sandbox intact.

In **Live chart → Paper order → Options chain**, pick an expiration and strike range. Choose an ask to buy or a bid to sell an owned contract. Check the limit and total before submitting. Vertical, straddle and strangle show two-leg premium previews only. Scroll to the bottom for the next expiration or use the next expiration button. IV lines build from observed quotes. Check the delay beside the chain.

In **Paper Trade automation → OpenAI + SMA**, choose Shares or Options next to risk. Review the destination before starting. Webull uses DAY limits. Stop prevents new submissions. Manage already submitted orders in Webull. Local options require an immediately executable limit. Close them before expiry because the simulator has no settlement engine. See [permissions and limits](docs/webull.md) and [verification](docs/verification.md).

### Watchlists, imports and automated trades

Open **Watchlists → New watchlist** under your local profile. Enter tickers or load a holdings CSV. Edit the list to add or remove symbols or associate an optional portfolio tag. A tag never places orders or changes the portfolio. Imported watchlist values are a snapshot.

For a simulated starting portfolio, use **Paper portfolios → New paper portfolio → Import holdings CSV**. Check the preview and available cash before creating it. Import one export per portfolio. The compact and expanded files represent alternative snapshots. Whole shares, market value and reported gain determine opening cost. The cash sweep populates available cash. Adjust it if necessary. No historical orders are invented. Portfolio P&L changes as newer prices arrive. Imported holdings can cause Webull quote polling.

Open **Paper Trade automation** from navigation or follow **Automate** on the chart. Select a portfolio, paste up to 30 distinct symbols (for example SPY, MSFT), or use a watchlist to populate the field. Trim longer lists before starting. ⭐ **SMA crossover** is the suggested starting point. **EMA** uses faster weighting of recent prices. Both buy on upward crossings and sell held shares on downward crossings. **RSI** buys on recovery above 30 and sells on a drop below 70. **MACD** trades crossings of its signal line. Only the ✦ option calls OpenAI. **OpenAI + SMA** uses the chart analyst and reviewer and can decline. Each completed regular-session minute can use two paid calls per symbol. There is no session token cap. The chart and Replay also have a single-symbol strategy selector.

Keep the automation tab open. Only one run per portfolio is active. Starting another replaces it. For local shares, Stop cancels queued automatic orders. Decisions use the available data at the close. Local share fills require a later eligible observation, sufficient funds or shares and an unexpired decision. Open a ticker in another tab to view its chart. The activity table shows recent decisions. Portfolio order history supports symbol and status filters and retains fills and skips that produced an order.

The open app displays a dismissible alert for each new portfolio fill. Enable desktop notifications on the automation page for browser alerts where permitted. These alerts follow the active local profile, share a browser cursor across tabs and exclude replay accounts.

### Manual limit and stop orders

In **Paper order** or paused Replay, select Market, Limit or Stop. Enter the price for a limit or stop, choose whole shares and press Buy or Sell. Close position uses the sell rule for the full position. Market orders retain the displayed or next-trade choice.

| Order | Buy | Sell or close |
| --- | --- | --- |
| Limit | At or below the limit | At or above the limit |
| Stop | At or above the stop | At or below the stop |

Only trades observed after submission qualify. Advance replay to process orders. The first matching recorded trade supplies the entire fill price, so a stop can fill past its trigger. Candle highs and lows alone do not trigger orders. There is no automatic expiry, cash reservation, partial fill or linked cancellation. Cash and shares are checked again at execution. Cancel an unfilled order under **Pending manual orders**. History shows the requested price and actual fill separately.

### Gemini voice and coordinated paper decisions

Restart FastAPI after updating and refresh the dashboard. Open **Chart chat → Start Gemini voice** on localhost and allow microphone access. Ask what happened on the latest paper decision, then ask a follow-up. End voice to type again. Reopen the conversation in Recent chats to see transcribed turns. Closing the drawer or changing chats ends capture.

FastAPI reads `GEMINI_API_KEY` from the environment or ignored root environment file. The optional `GEMINI_LIVE_MODEL` defaults to `gemini-3.1-flash-live-preview`. Gemini receives microphone audio and a snapshot at connection time containing the completed candle, available indicators, excerpts from six recent exchanges and up to four recent automation outcomes when available. Both text and voice can refresh data on request. Try “List my paper portfolios”, “What do I own in Default?”, or “Look up SPY on Webull”. The assistant can search tickers, request a timestamped quote and read up to 60 regular-session minute bars. Portfolio marks can be older than quotes.

On Live chart or Replay, ask “What does this chart show?” Text can receive a frozen chart with each question. Voice requests a chart image on demand and uses an additional Gemini vision call. The [shared instructions](backend/assistant_prompt.md) load at server startup. Lookups share requested data with the provider and cannot place orders.

The app saves transcript text in browser history and does not save audio. Provider usage can incur charges. The separate saved-decision voice page still uses OpenAI.

For **Paper automation**, use Replay or a regular-session live chart in OpenAI mode. Enable **Screen for SMA crossovers first**, start automation and advance replay across a completed candle. Expand **Scanner evidence** in the activity table. With screening on, OpenAI receives up to three calls per candle (scanner, analyst and reviewer). No candidate skips chart review. A candidate can still receive WAIT or a veto. Inspect the order or skip, advance to a later eligible price for a fill, compare balances and press Stop. This version screens one symbol per run without watchlist ranking or a session spending limit.

Bullward is a local stock workstation built with FastAPI, Vue, SQLite and Lightweight Charts. It displays recorded market activity, indicators, paper accounts and historical strategy results. **Every order and fill is simulated.** External orders are restricted to Webull’s sandbox.

- [Webull setup and permissions](docs/webull.md). Open **Live chart** and use **Trading session** to view regular, premarket, after-hours, overnight or combined candles. Saved Webull history remains visible when direct refresh fails. The December 6 connector import is local to this machine.
- [Historical SMA results and assumptions](docs/backtesting.md)
- [Observed verification results](docs/verification.md)
- [Feature inventory](docs/feature-inventory.md) and [owner preferences](docs/user_preferences.md)

## Dependencies

Reuse the existing Python 3.14 and Node 24 environments. The backend uses pooled `httpx` clients for Webull, Schwab and news, and declares `websockets` directly. The frontend uses the existing npm lockfile. Follow AGENTS.md before installing software or editing dependency files.

## Setup and run

For a fresh machine, after setup approval, restore dependencies from the project root with `python -m pip install -r backend/requirements.txt`, then run `npm ci` from `frontend/` to restore the locked Vue packages.

Start both services from the project root with the durable launcher:

```text
python -m scripts.services start
python -m scripts.services status
python -m scripts.services restart
python -m scripts.services stop
```

The launcher starts FastAPI first, waits for `/api/health`, then starts Vite. Each process is detached from the calling terminal, so closing an Orca agent or shell does not stop the workstation. Logs and ownership metadata stay in the checkout's ignored `.bullward-local/` directory. A repeated `start` reuses healthy services; it refuses a port owned by something else. `stop` signals only matching processes recorded by this launcher.

Open the Vue app at `http://127.0.0.1:5175/`. The backend health route is at `http://127.0.0.1:8001/api/health`; the same route through Vite is `http://127.0.0.1:5175/api/health`. Use `--no-live` for an offline/local-data backend or `--backend-port` and `--frontend-port` for an isolated stack.


Build the frontend from `frontend/` with `npm run build`. The exact checks and observed results are in `docs/verification.md`.

## Dashboard and Technical

Both Webull charts start on **All sessions** and retain history outside regular hours. Use [PaperTrade chart](http://127.0.0.1:5175/?source=live&feed=paper) for automatically refreshed sandbox candles. **Technical → Check PaperTrade** tests read access. Sandbox chart bars stay separate. Option quotes may use delayed sandbox data. For local automation choose **Regular** on the production chart.

Home shows the active profile’s simulated portfolios, the Eastern market clock and the last known SPY (market benchmark) price with its comparison time. Select a portfolio to open its ledger. **Live chart** and **Replay** open their respective charts. **Technical** reports local archive coverage and recent Webull access results.

## Chart workflow and SmokeTest

Crossover history and candle data start collapsed. Use **Show more crossovers** or **Show more candles** to render their entries; **Show fewer** removes them again. The prominent **Show SMA markers / Hide SMA markers** button in the chart Indicators menu controls chart arrows/text independently. Markers start off in the main workstation; SMA lines remain visible.

The header switches between light and dark mode. A warm tint indicates a live feed or playing replay. The live chart opens at 1D. Its summary aggregates available candles over the selected preset ending at the latest candle. Expand or collapse individual candle details below it.

The inspector stays visible. **Refresh** beside Candle interval sets the chart update target independently of candle duration. The default is five seconds. Real-time requests approximately one-second polling. Last trade shows observation age, including quiet periods. Completed PaperTrade bars still refresh about once a minute. **Ask about chart** opens analysis on the right and uses the latest completed candle when the selected one is forming. The round button at bottom right opens chat on every page. Open Live chart or Replay for a chart assessment. Choose a suggested question to edit before sending. Reopen conversations under **Recent chats**, or use **Chats** on narrow screens. **New chat** starts a separate conversation in the side panel. Close either panel with its Close button or Escape while focused inside.

In **Paper order**, select a portfolio, enter a ticker and press Enter to select it for orders. **Show in chart** displays that stock. The ticket shows its last recorded trade and time. Changing stocks through chart search also updates the ticket. Stocks share portfolio cash and have separate positions. Webull snapshots are polled for the displayed production ticker and additional stocks with open positions or pending orders. A pending order needs an eligible trade. Use the regular session for automated orders.

Open **Live chart** to view SPY at one minute by default (any ticker via search or `?symbol=`; an unsupported ticker shows a notice). The timeframe selector also offers 5 minutes, 15 minutes, 1 hour, and Daily. Each switch receives a history snapshot and then updates for that interval on a new WebSocket. Hover the chart, use the candle-time selector, or select a table row to inspect OHLC and volume. The inspector shows whether the interval is forming and how many minutes have observations. The dashboard reports Webull feed status separately from its FastAPI socket and shows the UTC time and age of the newest source observation.

The chart uses the exchange-calendars U.S. equity schedule for Nasdaq regular sessions, including holidays and early closes. It starts recording when FastAPI runs and builds history from the local store. An empty database starts with an empty chart. Unknown volume appears as **Unknown** with no bar. `GET /api/history?symbol=AAPL&interval=5m` returns the matching stored history. Set `INVEST_LIVE_FEED=0` before starting FastAPI to view previously stored data with the Webull connection disabled. `INVEST_OBSERVATIONS_DB` overrides the SQLite file.

From the project root, run `python scripts/smoke_test.py`. This starts both services on temporary free localhost ports, checks the known fixture through the frontend proxy, opens a browser, and asks you to perform the visible checks before entering PASS. It stops its own services on completion/failure. This is a **manual-assisted browser SmokeTest**, not the fully automated workstation test in Prompt 14. Agent mode is `python scripts/smoke_test.py --no-open --browser-result-file .smoke-browser-result.txt`: open the printed URL and write PASS to that fresh file only after actually observing the browser checks. The runner consumes the file and cleans up its services.

Run `python scripts/smoke_test.py --fixture` to check the live chart path with labeled constructed prices. The runner prints the temporary directory and the expected chart values. To trigger each step, create the named empty file in that directory, for example `New-Item -ItemType File -Path "<temporary-directory>/update"` in PowerShell. Run `python scripts/smoke_test.py --live` during the regular session to follow a real Webull quote. Both modes use a disposable database and let the tester disconnect the upstream feed while leaving the FastAPI socket connected.

For the UTC chart conversion checks, run `node --test frontend/src/chartData.test.js` from the root.

## SQLite observation store

The default database is `backend/data/market-observations.sqlite3`. Initialize it from the project root with `python -m backend.observations`. The receiver also initializes it when the first quote arrives. Both commands accept `--db PATH` for a different file.

Each row retains the normalized market observation, source, ticker, source time in Unix milliseconds, and backend receipt time in UTC. The recorder compares the full decoded payload after sorting its JSON keys. An exact repeat keeps the original row and its receipt time. Changed payloads at the same source time remain separate. When a provider identifies a revisable event, the changed row can link back to the previous version. Webull snapshots have no revision identifier here.

Read one row per `id` to count each stored observation once. Use `ORDER BY received_at_utc, id` for receipt order or `ORDER BY source_time_ms, id` for market time. Run `python -m scripts.check_observation_storage` for the disposable storage check. It prints labeled test rows and verifies they persist after restarting the recorder.

## One-minute candles from observations

Run `python -m backend.candles AAPL` to read the default SQLite database and calculate candles for AAPL. Use `--db PATH` for a different database or `--as-of 2026-11-09T15:01:00Z` to use only observations received by that time. The command prints an empty list when the selected ticker has no observations.

Each result contains a six-field `candle` with the UTC minute start, open, high, low, close, and volume. The `ended` flag sits outside the candle. Late observations and linked corrections can update a candle after its minute ends. A `null` volume means the session counter did not provide enough information to calculate the minute's total.

Run `python -m scripts.check_minute_candles` for the disposable storage and calculation test and `python -m scripts.check_timeframes` for the higher-timeframe and calendar checks.

## Replay a recorded session

Open **Replay**, choose the recording if several are available, set two inclusive UTC dates and press **Play**. **Dashboard → Return to replay** restores the player. **Live chart** opens Webull separately. The current tab remembers the selection, frozen receipt ceiling, cursor, interval and paper book. A reload restores playback except when automation was armed. Leaving the workstation stops automation. A chart pop-out is a frozen copy.

Play advances by receipt minute and includes the last update. Every intervening observation contributes to the candles. Pending orders switch playback to individual receipts. Use **Pause**, **Start paused** or **Restart replay** and **Next observation** for precise stepping. Restart creates a separate simulated book. Dates select stored receipts only. The HTTP API retains its exclusive upper time bound.

For a separate, repeatable strategy evaluation, open **Backtest** or follow the [CLI instructions](docs/backtesting.md).

Replay reads the saved session without changing it. The chart uses only observations in the selected receipt range, so include a preceding minute if its cumulative volume is needed to calculate the first candle's volume. Candle timestamps still follow market time and the same regular-session calendar as the live chart.

Run `python -m scripts.check_replay` for the backend check and `python scripts/smoke_test.py --replay` for the browser and SQLite check against a separate constructed recording.

## Chart range and candle interval

Use the time controls above or below the chart. **1H** shows the latest hour of 1-minute candles. **1D** shows 24 hours with 5-minute candles, **5D** shows five days with 15-minute candles, and **1M** shows 30 days with hourly candles. **All** fits the loaded candles at the current interval. Each range ends at the newest available candle. Set **Candle interval** independently to inspect a range at a different granularity.

**Reset view** reapplies the selected range. Drag or zoom to inspect another part of the chart. In replay, changing the candle interval redraws the current observation. You can also zoom saved replay pop-outs.

Open **Indicators** beside the upper Range controls to show or hide chart overlays and oscillator panes. **Show SMA markers** controls crossover arrows and labels independently. A sparkle identifies AI-powered actions such as **Ask about chart**, **Start paper automation**, and **Start voice**.

## Indicators and paper account

Use **Profile** in the header to change your display name, avatar or optional bio, or to create another local profile. The first visit selects a Default profile. Open **Paper portfolios** to create or rename portfolios, select a decorative symbol, see positions and place simulated orders. Every profile starts with one Default portfolio. The original live ledger belongs to the first Default portfolio.

The live chart selector shows the symbol, name, equity and daily percentage change for each portfolio in your active profile. Equity is cash plus shares at the latest recorded price. Daily change compares equity with the balance at the start of the latest recorded Eastern market date, using the last regular price before that date for overnight positions. Closing the last position preserves that day's realized result. The automation page also shows overall return on contributed capital, a positions sidebar and order history. The auto trading label follows the selected portfolio and, on a live chart, its ticker.

### Set simulated AI risk

In **Paper Trade automation**, select a portfolio and **OpenAI + SMA**. Choose **OpenAI risk** below the strategy. Changes save immediately for that portfolio, including during an active run. Chart chat uses the same setting.

Select a paper portfolio and a completed live candle. Send `/risk` to read its setting. Send `/risk conservative` to buy one share only when flat, `/risk balanced` to restore normal sizes, or `/risk aggressive` to triple configured buy and sell sizes. “Set risk to aggressive” also works. The setting persists and affects future OpenAI automation snapshots. It does not start a run, change pending orders or affect SMA-only trading. The model still needs a matching crossover, a reviewer acceptance and an eligible paper account. See the [design notes](docs/design-pipeline.md).

Use **Hide settings** inside the compact Indicators panel to collapse its editor while calculations continue. **Show settings** restores the form. Use **Apply SMA windows** to set the short and long windows. The chart draws both averages and marks confirmed crossovers. Under **Indicators**, choose EMA, MACD, RSI, session VWAP, SMA or rolling price range. The panel suggests candle intervals and shows warm-up requirements. Enter a name and choose **Add indicator** to save the configuration in SQLite. Select a completed candle to inspect its values. See the [indicator guide](docs/indicator-guide.md) for recommended intervals, examples and calculation details.

Open **Paper portfolios** for live paper accounts. Pause **Replay** for its separate account. Manual replay orders default to the displayed recorded trade, even at the final frame. Use the fill button for a pending manual replay order or select **Next eligible trade** to practice delayed execution. Live portfolios default to waiting and can explicitly use the last recorded Webull trade when available. Check its timestamp first. Cached chart bars alone cannot fill an order.

Each account starts with $1,000. The simulator assumes full execution at the last trade with zero fees, spread and slippage. It checks cash and shares. Hold and wait leave balances unchanged. Use the account selector to reopen the order and P&L history of any replay that has orders.

The P&L table records fills and completed regular-session one-minute candle valuations while shares are held. Realized and unrealized P&L use weighted average purchase cost. The event and price times are shown in UTC. The paper-account balance is simulated. Existing replay observations remain read-only.

Run `python -m scripts.check_prompt9` for the calculations and `python scripts/smoke_test.py --prompt9` for the browser workflow with a disposable SQLite database and the live feed disabled:

1. Play **SMA** with windows 2 and 3. Reset the chart view and check the upward marker at 14:34 UTC and the downward marker at 14:36 UTC.
2. Play **RANGE**. Add **Range 2** and **Range 3** as rolling price ranges. Select 14:32 UTC and compare 5 and 6. Submit a window of zero to check the validation message. Refresh and verify that both valid settings return.
3. Start **AAPL** paused and choose **Next eligible trade**. Buy 4 at the first frame and advance once to fill at $100. Advance through 14:32:05 UTC and sell 1, then advance once to fill at $110. Advance through 14:33:01 UTC and close the position, then advance once to fill at $105. Try to sell one more share and verify the rejection.
4. Check **P&L history**, then create the empty `restart` file in the printed fixture directory. The runner resends the first request and restarts FastAPI. Open **Paper account**, select the saved AAPL replay, and compare the history again. Write PASS to the printed result file after the check.

## Decisions on a completed candle

Post a completed candle's UTC start to `POST /api/decision-snapshots`. The server freezes the observations and revisions it had at the candle close, calculates the SMA pair, and reads the paper ledger as of that same time. The returned snapshot contains the chart data and a unique ID. Creating or reading a snapshot makes no model request.

```json
{
  "symbol": "AAPL",
  "interval": "1m",
  "timestamp": "2026-11-09T14:32:00Z",
  "short": 2,
  "long": 3
}
```

For Replay, include a `replay` object with `start` (UTC receipt range start), `cursor` (the current observation ID), `through_id` (the original replay ceiling), and, if an account has been opened, its `book` UUID. Replay must have reached the selected candle's closing time.

Post `{"snapshot_id": "<snapshot UUID>"}` to `POST /api/decisions`. The result separates the model proposal from frozen facts and backend validation. `GET /api/decision-snapshots/{id}` returns the saved snapshot and `GET /api/decisions/{id}` returns the saved result. The endpoint leaves the paper ledger untouched. The proposal uses the configured order size for buys and sells. Set `INVEST_PAPER_ORDER_SIZE` in the backend environment to change the default of one share.

The OpenAI provider uses the backend's `OPENAI_API_KEY` environment variable. The backend also reads the ignored root `.env` and accepts the existing `OPEN_API_KEY` alias. Explicit process settings take priority. Paid calls require a user action or enabled automation. Run `python -m scripts.check_decisions` for the local HTTP smoke test with a controlled provider. To make one real OpenAI request against a separate constructed database, supply the key in the environment and run `python -m scripts.check_decisions --live`. [OpenAI Decisions API](https://developers.openai.com/api/docs/guides/decisions)

## Ask about chart and review

Select a completed candle and click **Ask about chart**. The app freezes the chart at that candle and displays the AI analyst and reviewer results, the crossover check and call timestamps. The manual action does not submit orders. Live AI calls require `OPENAI_API_KEY`. Run `python -m scripts.check_decisions` to test the backend with controlled replies.

On Live chart or Replay, open **Chart chat** and ask “What does WAIT mean?” or “Assess the current chart.” Live assessments use the selected ticker and paper portfolio. For “Should I wait?”, choose **Explain the rule** or **Assess current chart**. Expand a tool result to see what the backend returned. Chat and Chart analysis share the same decision, including the provider’s probability when supplied. If the chart changes during analysis, the reply stays in chat with its original ticker and time.

After assessing a chart, move to a later candle and ask “Run a new decision for this chart and compare it with the earlier assessment.” The comparison uses the last completed assessment in this conversation with the same ticker, Live or Replay mode, and market data source. It reports both cutoffs and any returned probabilities. **New chat** starts with a fresh conversation ID and an empty transcript.

The browser keeps up to 20 recent chats per profile in local storage, with up to 30 exchanges each, subject to browser storage space. The selected ID stays in tab session storage. Refreshing the tab restores the transcript. The next message sends the ID and up to 12 recent context turns. SQLite links that conversation ID to saved Decisions API results, so the assessment tool can retrieve a matching previous result after a backend restart against the same database. Saved chats survive closing the tab on this browser and site until cleared or displaced. The first upgrade imports the old tab transcript if available. Starting a new chat leaves the saved decision records in SQLite and gives the new conversation its own history.

`POST /api/chart-agent` accepts `question` and an optional `chart` with `snapshot_id` and the tagged PNG `image_url`. It returns `answer`, the original `tools` results, and an `error` if the agent run fails. `python -m scripts.check_chart_agent` checks the SDK connections, and `python -m scripts.smoke_test --workstation` exercises the chat in Edge or Chromium with controlled replies.

See the [workstation feature inventory](docs/feature-inventory.md) for current features and retired demos.

## Paper automation

On the live chart or in a paused Replay, choose the interval and SMA windows, then select **Start paper automation**. Keep that chart page open. The automation starts with the next completed candle and saves a separate chart capture and review for each newly completed candle. In Replay, playback waits for analysis before moving to the next observation. The automation table shows the crossover, proposal, verdict, saved decision ID, and order or skip.

An accepted, eligible buy, sell, or close queues a paper order for the next observed price after submission. Cash and shares are checked again at the fill. The decision expires five minutes after the candle close. Replay uses its recorded clock for this check. A newly received price from before the cutoff is skipped. Hold and wait create no order. **Stop paper automation** cancels pending automated orders and prevents later model replies from placing orders. Restarting FastAPI disarms prior runs while keeping their history.

Constructed data may trade only in a disposable replay account. The browser check creates one in a separate database and uses fixed provider replies. Run `python -m scripts.check_automation` for the duplicate, Stop, and expiry checks and `python scripts/smoke_test.py --automation` for the browser check.

For the browser fixture, start Replay and step to the 14:34:05 UTC observation. Start automation. Step to 14:35:05 for the approval and pending order, 14:35:15 for a fill at $7, and 14:36:05 for a reviewer veto. Compare cash of $993, one share, and both decision links. Stop automation, then confirm the smoke test. It repeats the approved request and checks SQLite for one fill.

## Discuss a saved decision by voice

Open **Discuss in chat or by voice** on an analysis or automation row. Text chat sends the server-read decision summary, linked paper outcome, question and up to four earlier exchanges to the OpenAI Responses API. The server requests no tools and disables response storage. Chat cannot submit an order. The conversation clears on leaving. Voice uses a separate session with that saved summary and microphone audio. Run `python -m scripts.smoke_test --voice-auto` for the controlled browser checks.


Select **Discuss in chat or by voice** from a saved chart analysis or paper automation result. You can also open **Chat & voice** in the workspace navigation and load a saved decision by ID. The view shows the proposal, reviewer verdict, validation, and recorded paper outcome.

Start FastAPI with `OPENAI_API_KEY` in its process environment and GPT-Live access for that key. Open the dashboard on localhost, select **Start voice**, and allow microphone access. The browser streams audio over WebRTC to OpenAI. FastAPI supplies the selected decision and the paper outcome linked to it. The voice session can explain that record and identify missing evidence. Select **End voice** to release the microphone.

For a live check, ask “What did the agents decide for this symbol?” and then “What happened to the paper account?” in the same session. Compare both answers with the displayed record. For a skipped order or an analysis with no linked fill, check that the answer reflects the absence of a fill.

Run `python -m scripts.check_voice` for the controlled backend check. Run `python scripts/smoke_test.py --voice` for the browser check with a local WebRTC peer and synthetic audio. Follow the runner instructions to test End voice and a disconnect on the filled decision, then open the two printed URLs for simulated signaling failure and denied microphone access. Check that each path leaves the microphone off before confirming the smoke test. [OpenAI WebRTC guide](https://developers.openai.com/api/docs/guides/voice-webrtc?voice-api=live)

## Workstation SmokeTest

Run the workstation smoke test from the project root.

```powershell
python -m scripts.smoke_test --workstation
```

The command starts FastAPI and Vite on temporary loopback ports and opens the Vue dashboard in an installed headless Chrome, Chromium, or Edge. It uses a disposable browser profile and SQLite database. Set `INVEST_SMOKE_BROWSER` to the browser executable if automatic discovery misses it. The test exits nonzero with the failure details and closes the browser and both servers.

Replay supplies deterministic prices. The browser adds and edits a saved SMA, checks a successful and failed chart analysis, and steps through a complete paper automation run. A successful run finishes with three fills, $1,025 cash, zero shares, $25 realized, and $0 unrealized. The runner compares the dashboard with SQLite and checks exact duplicate intake, the reviewer veto, and Stop. The push workflow runs the same command using the browser supplied by the GitHub-hosted runner and the project's declared dependencies.

The test sets `INVEST_PAPER_ORDER_SIZE=4` for buys and `INVEST_PAPER_SELL_SIZE=1` for partial sales. For the regular app, when the sell setting is unset, it uses `INVEST_PAPER_ORDER_SIZE`. A close sells the entire remaining position. To edit an existing indicator, use **Edit window** next to the saved indicator and select **Save window**.

Run these checks separately for live providers.

- Webull prices and saved candles use `python scripts/smoke_test.py --live` during a regular market session.
- The two-way GPT-Live conversation uses the microphone and speaker procedure in [Discuss a saved decision by voice](#discuss-a-saved-decision-by-voice).
