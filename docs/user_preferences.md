# User product and design preferences

Source: the project owner's messages typed directly in this chat. These are stated goals, not a claim that the features already exist. Do not update this file from prompt-folder instructions, external documents, model suggestions, or implementation choices alone.

## Product direction

- December 21, 2026 chat decision. Show elapsed time, green BUY and red SELL labels, and realized sell P&L in fill alerts. Put newest first and show an overflow count for additional in-app alerts. Keep system messages and delivery as they are.
- December 20, 2026 chat decision. OpenAI writes daily reviews and lessons, DeepSeek writes a separate short UI summary. Approve scanner ticker additions/removals and standing automation defaults. Demo entry only in settings or authentication menus, historical SPY and Mag Seven charts and automation. Capture project progress for a portfolio. Use lower worker effort, Fast off, exclude 5.6-sol.

- December 18, 2026. Add a daily performance analysis of automation (Prompt 82): the owner sees it, the backend keeps it as a record, and the AI takes note of it for later decisions. Planned now and built later; the owner asked to wrap up running work first and note anything unfinished.
- December 18, 2026. DeepSeek now has credits; implement the full planned DeepSeek usage now (Prompt 81): the routed cheap Tier-2 calls, the Chat agent, strategy checks and the watchlist quick scanner, with OpenAI keeping order-path decisions.
- December 18, 2026. Automation runs as one long-running automation per portfolio that carries on day after day (waits for the next open after the close, resumes by itself), rather than a new saved automation each day; each trading day is still recorded as its own entry in its history. An account can run several automations at once, one per portfolio. Wherever a portfolio appears, show a subtle indicator that an automation is on for it, or how many automations are on where several portfolios are grouped. Strategies stay behind one Auto button; the owner asked for the daily, intraday and event-driven re-selection with limits on switching described in Prompt 80.
- December 18, 2026. Chat agent: remove voice from the Chat agent but keep Gemini's voice capability in the codebase. Future plan (keep a reminder until built): a voice setting that reads alerts and events aloud as notifications, like advanced brokerages; open-ended and should fit Bullward. AGENTS.md: apply all the reviewed rule additions and removals; the real-money trading checklist is temporary.
- December 18, 2026. Build the DeepSeek integration now. Move the Chat agent to DeepSeek (the owner asked to replace its Gemini API with DeepSeek). Automated trading should not be limited to "OpenAI + SMA": remove the strategy dropdown, let the Recommended settings show which strategy is used, and have an AI layer check each strategy and pick the best one or ones. No cloud deployment: the target is the owner's Proxmox homelab, reached mostly over Tailscale for personal use; a domain may come later but probably not yet. Keep homelab notes in a `Proxmox/` folder.
- December 17, 2026. Use DeepSeek alongside OpenAI during automated trading, specifically for high-frequency calls and rapid scanning, to take advantage of its low cost (no DeepSeek credits yet). The app's own OpenAI calls stay. Deployment path: local now, then the owner's Proxmox homelab server, then possibly a cloud service (superseded December 18: no cloud); accounts and the frontend and backend should stay transferable.
- December 17, 2026 chat decision. Find and fix frontend issues (including links that sometimes fail) and backend issues found through testing. Clean up leftover classroom-activity features and material, Yahoo Finance remnants, class exercises and AAPL-only behavior. This supersedes the earlier AAPL dashboard default and the image-only chart-reading exercise preference below.
- December 17, 2026. Calibrate backtest costs slightly for high-liquidity tickers, extend the daily lookback used for swing strategies (changing indicators is allowed), store signal parameters on runs so recommended strategy variants can start live, show the sweep results in the app, and run the live paper verification only at the market open. Restyle the manual trading window to look like a professional brokerage terminal that stays technical and does not look like a vibe-coded web page. Massive is used only to check news and to give news information to automated trading, not for price history.
- December 16, 2026. Strategy lab direction. Universe SPY, QQQ, AAPL, NVDA, TSLA and MSFT. Horizons scalp, intraday and swing: the user chooses and the app recommends. Pass bar, adjustable in the app: out-of-sample net profit after spread, slippage, fees, delay and a flat 35% tax; profit factor above 1.3; max drawdown under 10%; at least 100 trades; most walk-forward folds positive. A failing strategy shows a loud red scorecard with a confirm step but paper automation can still start, and recommendations list passing strategies only. Execution stays paper and preview only. Price history comes from Schwab. Add an analyzer page for a stock or option with a verdict. Model-dependent tests use mocks, and the app's own OpenAI calls stay as they are.
- December 15, 2026. Publish the merged main branch to GitHub and restore and verify the local Bullward dashboard and backend.

- December 15, 2026. Merge the integrated improved-backend work into main.

- December 15, 2026. Integrate the reviewed engine-wal and ui-telemetry work into improved-backend and verify the combined application.

- December 14, 2026. The long-term goal now includes personal live trading through a linked brokerage account, superseding the earlier simulation-only product goal. Explore in-app Webull linking if feasible. Retain paper trading during this infrastructure milestone.
- December 14, 2026. Improve algorithmic, AI and combined strategies with signals such as IV crush, theta decay and upcoming events. Display Schwab and Massive information and make it available to automation. The owner reports having implemented those APIs. Their availability in this checkout still needs verification.

- December 11, 2026. Keep paper portfolio storage local and out of Git. SQLite is acceptable. Run the live market feed and other available services. The owner confirmed Gemini works for the chatbot.

- December 11, 2026. Keep Bullward dependency installation inside the project checkout and update the agent instructions and handoffs as prompts progress.

- December 11, 2026. Use `main` for ongoing development, replacing `codex/ai-automation` as the primary working branch. Archive the same current snapshot on `beta-inclass` and leave that branch unused. Plan to move from Codex Desktop to Orca IDE using the GitHub repository.

- December 10, 2026. Remove the inspector toggle, show data age and put a refresh selector beside candle interval. Continue into later option expirations when scrolling.

- December 10, 2026. Link the existing Webull paper portfolio, identify it by logo and let AI automation use its size and submit sandbox orders. Add an options choice beside risk for both portfolio types. Use Webull for the manual chain, with calls left, puts right, IV lines, volume and open interest bars, strategies and adjustable strike counts. Discuss other providers only in chat.

- December 10, 2026. Show the existing risk setting on Paper Trade automation, superseding the earlier backend-only preference. Let text chat and Gemini voice read paper portfolios, look up Webull tickers and inspect charts. Use Stop in the manual order menu and require a price for Stop and Limit.

- December 10, 2026. Expand automation strategy choices beyond SMA to include RSI, EMA and other indicators. Mark recommendations with a yellow star and distinguish OpenAI strategies with a separate AI symbol.

- December 10, 2026. Show company or fund logos beside automation tickers, round portfolio percentages to two decimal places and keep Report 3 brief.

- December 10, 2026. Make order dates prominent and default order history to Today with an All option. Support bulk automation ticker entry and prominent daily and total percentages.

- December 10, 2026. Allow deleting paper portfolios. Move the picker right, show meaningful imported performance, use readable red/green market lines, rank holdings by total value with Show more, and shorten unused chart space.

- December 10, 2026. Let chart chat influence simulated AI automation risk through the backend. Leave dedicated risk controls out of the frontend for now. Show auto trading status on the live chart and automation page, plus color-coded daily and overall returns. Test Webull PaperTrade with one simulated SPY share if supported. Publish the reviewed application and report on the existing automation branch.

- December 10, 2026. Show “Value in shares” in the automation portfolio summary and put positions in a separate side panel.

- December 10, 2026. Add Paper Trade automation with SMA or OpenAI, single or multiple tickers, simulated buys and sales, fill alerts and readable portfolio history. Watchlists belong to the user account by default with optional portfolio tags. Support both holdings CSV layouts and preserve existing P/L when importing lists or creating portfolios.

- December 10, 2026. Support simulated manual limit and stop orders for purchases and sales alongside market orders.

- December 10, 2026 browser comments. Keep the header icon alone, show market mini-charts, remove the portfolio explanation and forming-candle notice, align chart controls and show owned shares in the order ticket.

- December 10, 2026 chat decision. Keep the progression from main through the previous feature branch to AI automation, with AI automation serving as the primary working branch.

- December 9, 2026 chat decision. Prioritize the core Activity 5 agent connection to simulated trading and use Gemini for voice in the existing chat with conversation history. The full classroom exercise is outside this request.

- Build an investing and trading application for the owner and other people interested in trading, including people with trading knowledge who want AI assistance.
- Support options trading as well as general market research.
- Provide an automated trading bot and a general, clean interface for charts, indicators, and option chains.
- Provide advising alongside charts and automation, with a Decisions API as part of the intended direction.
- Replace Yahoo Finance with Webull for market data. The earlier simulation-only goal was revised December 14, 2026.
- Use Webull for the main candlestick chart and general workstation market data as well as replay. Use the local environment keys and keep the environment file out of Git.
- Prioritize two SMAs, crossovers, understandable orders, fills, balances and P&L, and historical backtests with explicit timing, assumptions and limitations.
- Connect checked AI decisions to SMA automation. Include grounded chat, chart vision and two-way live audio. Distinguish controlled tests from live observations.
- Use Python, FastAPI, and Vue. Keep the existing project root and incorporate the owner's future images, examples, designs, and Markdown prompts.

## Interface and information priorities

- December 20, 2026 chat decision. Keep the Live chart regular price and daily move visible, adding a smaller extended-hours price and percentage only outside regular hours. Put holdings and watchlists on the left with icons, regular and extended changes, selectable time ranges and total P&L when available. Use the underlying icon and a short ticker, date, strike and days-to-expiry label for options. Omit the year for same-year expiries.

- December 17, 2026 browser comments. Replace unavailable FRED dashboard market cards with existing live quote APIs and let the owner edit the section to show stock prices or paper portfolio values. Label the dashboard portfolio change “Daily,” including imported portfolios. Remove the Webull-paper-only OpenAI + SMA restriction so linked paper portfolios can use the other stock strategies and improved signals where the execution safeguards remain intact.

- December 17, 2026. Add a "Long-term" choice (within a year or longer) to the Analyzer's Duration & trading horizon. Spread and ATR rules built for short trades must not drive the reasoning for longer holds; the backend analysis must reason differently for longer durations.

- December 17, 2026. Add a hamburger menu on the left side that also shows the profile and settings. Add a scrolling digital ticker tape, like a brokerage or TV ticker, at the top of the pages (not on settings pages or where it does not apply). Let the paper order ticket, Paper Trade automation and other relevant sections pop out into separate windows so they can be moved to another screen. For the Webull Open P&L, calculate the percentage locally when Webull does not provide one.

- December 17, 2026 browser comments. Move Replay, Backtest and Chat & voice out of the main navigation into a Settings area. Split the Paper Trade automation setup panel into two halves on 16:9 screens and keep it single-column on portrait (9:16) screens and phones. Give the automation tickers box an autocomplete that suggests listings from company names or partial tickers (for example Apple or ap → AAPL or APP), accepted from a dropdown or with Tab; it no longer needs to be a traditional text box.

- December 14, 2026. In Order history, keep the latest few orders made on the same day visible by default and place a non-round `Show older orders` prompt directly below them to expand older orders. Add a **Closed Positions** block directly below **Positions** on Paper Trade automation showing realized gain and loss per ticker for today by default, with a range selector for weekly or longer periods.

- December 14, 2026. Remove the Indicators setup panel and the feature of adding indicators; keep indicators directly toggleable from the top-of-chart Indicators menu (superseding the earlier compact hideable indicator panel preference). In the manual order ticket, do not color `Shares` green, give `Options chain` a distinct button style, remove `Hold` and `Wait`, color `Buy` green and `Sell` / `Close position` red, and add color-coded price change to the mini quote. Use a pure black dark-mode background instead of dark green and ensure red and green percentage changes remain clearly visible in dark mode.

- December 10, 2026. Keep the floating chat launcher at bottom right on every page. This replaces the December 8 bottom-left placement.

- December 8 chat decision. Enter selects the order ticker, Show in chart displays it, and the ticket needs a quote. Put range statistics above collapsible candle details and volume, defaulting to one day. Offer light and dark modes and a slight tan tint while candles stream.

- December 8 chat decision. Remove the small introductory line, improve the suggested questions, add a circular AI chat launcher and show earlier conversations on the left of the window.

- December 8 chat decision. Allow collapsing the candle inspector, choosing the simulated account and stock in Paper order, seeing the Ask about chart result immediately, and opening New chat at the side.

- Hide the live candle data panel. Use session symbols for extended hours, a colored status dot beside Latest and a playback symbol in Replay.

- Keep the session dropdown beside ticker search with no visible title. Enter loads the chart. Show the inspector pop-out as an arrow beside the stock symbol.

- Place company and ticker search next to the chart interval and UTC controls. Show suggestions with stock icons without autofilling the query. Include the company name, icon and daily change in the inspector. Keep inspector paging controls in Replay only.

- Put manual paper order entry on Live chart. Show broad market benchmarks, oil, Bitcoin and held tickers across portfolios on Dashboard. Prefer Webull, supplement missing coverage with public sources and identify the connection for each price.

- Make local user accounts visually distinct from paper portfolios. Give paper portfolios and their creation action more prominence.

- Start on a chart-free Dashboard with paper accounts, portfolio and AAPL changes, market status, time and chart access. Show service availability and archives on a Technical tab.
- Allow simulated manual orders to fill while paused at the current price or ask for liquid stocks.

- Choose two replay dates, press Play and return to the chart to watch. Make the indicator setup panel smaller and hideable from within the panel.

- Add a profile button in the workstation header and a paper portfolio selector on the right of the live chart heading. Show each portfolio's symbol first, then its name, value and daily percentage change. Show zero percent when flat or unchanged.
- Create a default active profile and a default paper portfolio. Let users create profiles, select a generic profile picture and name the profile. Let each profile create and view multiple paper portfolios with editable names and decorative symbols and visible positions.

- Collapse crossover lists and candle data by default, with Show more/Show less controls; do not render their entries until expanded. Make the chart SMA marker visibility toggle prominent.

- Put the chart and candle inspector at the top of the workstation, above paper automation, indicators, and feed summary cards.
- Place timeframe controls above and below the chart, with a close-up using one-minute candles over a day or less.

- The manual Decision API control is an image-only chart-reading exercise with long, short, or wait, a returned choice probability when available, and the signal minute. It must not place trades. Include an educational flowchart.
- Clicking **Ask about chart** should bring the Decision API panel into view.
- Use the chart clock (saved-chart replay receipt time or live capture time), floored to the minute, for candle 3. Label its exact preceding one-minute price candles 1 and 2, oldest first. Both green bodies imply long; both red imply short; mixed, flat, missing, unreadable, or stale imply wait. Read each body against its own open and ignore candle 3, wicks, volume, and broader trend. Never skip a missing minute.

- Keep the interface clean and easy to inspect while retaining useful trading context.
- Make trading volume visible alongside charts.
- Make implied volatility (IV), changes in IV, and historical IV context visible and easy to compare. Avoid requiring a search or showing only an isolated current number.
- Provide a clear place to view charts, indicators, and option chains.
- Include EMA, MACD, RSI and VWAP with researched guidance on candle intervals and history. Show lightweight chart-aware suggestions and leave interval selection under user control.
- Support automatically suggested notifications or alerts for price changes and movements.
- Suggest stop-loss and take-profit levels where applicable, in the order screen or another appropriate place.

## Details still to be decided

The owner has not yet specified the final AI provider mix, alert thresholds or channels, stop-loss/take-profit calculation rules, options data provider, IV display format, or visual theme. Do not present implementation assumptions as user preferences.

## Chat decision record

- December 18, 2026. After a large Webull paper automation run, asked for a daily automation performance analysis for the owner, the backend and the AI (Prompt 82, planned). Asked that Codex UI work run at slightly lower effort and read less context. Asked running workers to wrap up and finish, with leftover work noted for later or dropped.
- December 18, 2026. Reported that DeepSeek has credits and asked to implement its full planned usage now (Prompt 81).
- December 18, 2026. Chose one long-running automation per portfolio with daily history entries, several automations per account (one per portfolio) with a subtle running indicator wherever a portfolio appears, and asked for Prompt 80. Also asked that Codex workers run `gpt-6.2-sol` (or `gpt-6.1-sol` by task, never 5.6-sol) with Fast mode off.
- December 18, 2026. Chose to remove voice from the Chat agent while keeping the Gemini voice code for a future spoken-alerts feature, applied the AGENTS.md review in full (real-money checklist marked temporary), and asked to commit.
- December 18, 2026. Started the DeepSeek build, moved the Chat agent to DeepSeek, replaced the manual strategy dropdown with AI-selected strategies shown in Recommended, asked for an AGENTS.md rules review, and chose Proxmox plus Tailscale with no cloud.

- December 17, 2026. Keep an `archive/` folder that AI agents ignore unless the owner explicitly names it, for material that is no longer needed but should not be deleted; agents may move suitable material there later. The reviewed `training/` folder was archived and its outdated `AGENTS.md` copy removed.

- December 14, 2026. Start the revamp on `improved-backend` with two supervised child worktrees covering the exchange calendar, SQLite startup, frontend routing and server telemetry. Review the work before merging.

- December 8, 2026. Requested Chart chat history, comparisons with an earlier assessment of the same ticker and data mode within one conversation, a New chat control, and screenshots of the verified flow.
- December 8, 2026. Requested a chart chat panel with expandable tool results and one consistent assessment in chat and on the chart. For unclear requests such as “Should I wait?”, offer a rule explanation or chart assessment. Keep responses for earlier charts off the current chart.
- December 8, 2026. Requested a read-only chart agent with rule lookup and explicit chart assessment tools. Bind assessments to a browser capture, ask for clarification on ambiguous requests, and verify tool registration before adding the chat interface.
- December 8, 2026. Selected Agents SDK `0.26.0` for backend dependency setup, replacing the initial `0.24.0` request while retaining `openai==3.52.0`.
- December 8, 2026. Requested session and freshness indicators, hiding the live candle panel, regular handoff updates and a tested explanation of Ask about chart.

- December 8, 2026. Replace Load ticker with Enter, put the session dropdown in its place and align the inspector arrow with the ticker.

- December 8, 2026. Requested chart-header search with suggestions for names such as Google and Anthropic, stock icons, daily change and a simpler live candle inspector.

- December 7, 2026. Move the order window out of Paper portfolios. Replace the Apple-only dashboard quote with broad markets and portfolio holdings. Approved public prices where Webull lacks coverage and requested explicit source labels.

- December 7, 2026. Create a branch named More tickers and more features and let the user enter any stock ticker on the chart. Webull remains the selected market-data provider.

- December 7, 2026. Use Part 4.3 as a benchmark for assessing the app, excluding the report and recording. The project is intended to go beyond the rubric and may deviate from it.

- December 7, 2026. Let each paper portfolio set starting funds, receive additional simulated funds, and show contributions separately from gains and losses.

- December 7, 2026. Improve chart zoom and drag responsiveness by applying the proposed fixes. Commit the accumulated changes to the current branch.

- December 7, 2026. Show only the user avatar in the header account control and move Paper portfolios to the right beside it.

- December 7, 2026. Separate user-account and paper-portfolio management so creating a portfolio does not get confused with creating a user. Recheck Webull after the subscription upgrade.

- December 7, 2026. Check Webull PaperTrade and production chart access during regular hours. Keep the Webull chart visible outside regular trading hours too.

- December 6, 2026. Replace the duplicate Chart tab with Dashboard. Keep replay accessible separately. Add Technical and paused fills. Explain both Webull key pairs with placeholders and leave the local environment file private.

- 2026-12-06: Confirmed Webull as the general data source and requested chart candles through Webull tools and OpenAPI, a subscription recheck, both service restarts and verification that Git excludes the environment file.

- 2026-12-06: Webull replaces the earlier tentative provider choice. Requested two-date chart replay, compact hideable indicator settings, SMA simulation and backtesting, and later integrated AI interaction. All trading stays simulated. The follow-up replaces the live demo and screencast request for this session with readiness checks and a short guide. Keep dependency manifests unchanged. Approved local Webull phone verification.

- 2026-12-06: Highlight the selected replay date range on the chart during Replay. Keep the live chart header as it is.

- 2026-12-01: Approved committing the SmokeTest fix. Requested local profile creation and selection and multiple paper portfolios with a chart selector and a positions view.

- 2026-12-01: Requested a complete workstation feature inventory and removal of the class exercise and mock app data.

- 2026-12-01: Show the date and time of every Decision API call. Use only the arrow on the chart pop-out button.

- 2026-12-01: Remove the redundant chart heading. Put a collapsible horizontal indicator menu beside Range and move the SMA marker toggle into it. Use a sparkle where the workstation uses AI.

- 2026-12-01: Requested timeframe controls above and below the chart that adjust the view automatically for readability.

- 2026-12-01: Requested frontend and backend support for EMA, MACD, RSI and VWAP, a researched timeframe and candle guide, and lightweight automatic suggestions based on the chart.

- 2026-11-19: Test **Ask about chart** and take the viewer directly to the decision area when it is clicked.

- 2026-11-19: Follow the saved Prompt 15 and verify the image-only chart exercise on the workstation.

- 2026-11-19 browser comment: compress crossover history and candle data using lazy expansion; provide a more visible control for SMA up/down labels on the chart.

- 2026-11-19 browser comment: move the chart to the top of the workstation.

- 2026-11-19: Requested the image-only Decision API exercise and the precise two-preceding-minute question above; verify green, red, and mixed pairs. This scopes the manual exercise and does not redefine the separate paper automation strategy.

- 2026-11-17: Review relevant Markdown files and create `report.md` containing only the GitHub repository link and latest commit link.

- Initial interview: investing/trading tool for personal and broader use; AI assistance, possible automation, options trading; Python/FastAPI/Vue; future reference images and prompts.
- Prompt 4 follow-up: explicit bot, chart/indicator/option-chain workspace, advising and Decisions API, suggested price alerts and stop-loss/take-profit levels, and visible volume/IV/change/history context. Create this preference record and maintain it only from explicit choices typed in this chat. Complete Prompt 4 and stop after it.
- 2026-11-12: resume the project after reviewing the project instructions and handoffs, and continue with Prompt 8.
- 2026-11-15: commit and push Prompt 8, retry any failed checks, then continue with Prompt 9.
- 2026-11-15: continue through all prompts under 9, including 9A–9D.
- 2026-11-15: commit and push Prompt 9, then continue with Prompt 10. The user expects the regular market session to be closed over the weekend.
- Commit and push Prompt 10, then continue in order with Prompts 10A and 11.
- Proceed to Prompt 12, the next prompt in the project sequence.
- 2026-11-16: commit and push the reviewed work through Prompt 12, then proceed to Prompt 13.
- 2026-11-16: commit and push Prompt 13, then proceed to Prompt 14.
- After each prompt, explain what it did and keep that reporting instruction in `AGENTS.md`.

- 2026-11-19: Provide pop-out windows for major workstation panels, including chart, inspector and quotes; support option-chain panels when implemented.

- 2026-12-10. Show compact option names and days remaining, flag automatic orders, allow collapsing and expanding decisions, and confirm before liquidating AI positions.

- 2026-12-10. Include shares and option holdings when adding portfolio tickers. Offer both instruments together. Give restarted AI automation the prior context and an analysis of the time away. Explain observed failures in chat.

- December 10, 2026. Use moon and sun icons for theme switching and slight gaps between Restore last settings, Start, Stop and Liquidate AI positions.
- December 10, 2026. Remove the beige paper trading background from Live chart.
- December 14, 2026. Remove the Indicators settings panel and adding indicators in favor of direct top-of-chart toggles; remove `Hold`/`Wait` from manual orders, style `Shares` neutrally and `Options chain` as a distinct button, color `Buy` green and `Sell`/`Close position` red, add color-coded price change to the order mini quote, and change dark mode to a black background with working red and green percentage changes.
- December 14, 2026. Keep the latest few same-day orders visible in Order history with a non-round `Show older orders` prompt directly below them, and add a **Closed Positions** block below **Positions** showing per-ticker realized gain/loss with a daily default and weekly/monthly/all-time range selector.
- December 15, 2026. Risk and exit thresholds (quote age, spot skew, spread limits, stop/take-profit percentages, 0DTE cutoffs) should be adjustable in future changes, for example through an "Advanced settings" option, rather than hard-coded only. Chat decision record: owner accepted the Wave 1 defaults and asked for this.

- December 18, 2026 chat decision: defer workstation service persistence across reboots. The deployment target is the server.

- December 20 chat decision. Limit Gemini review fixes to High findings 2–5. Defer local account authorization changes and Medium findings.
