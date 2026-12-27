# Brokerage accounts, live trading and their locks

What exists, what it stores, how it would be switched on and how to stop it. The design and its reasons are in `docs/design-pipeline.md` ("PAPER and LIVE environments"). Setup of the Schwab app is in `docs/schwab.md`, Webull market data and PaperTrade in `docs/webull.md`.

**State on December 24, 2026: every live order path is locked in the code. Bullward has never sent a real order.** Unlocking is a separate decision of the owner, after the real-money checklist in `AGENTS.md`.

## Two environments

| | PAPER | LIVE |
| --- | --- | --- |
| Accounts | Simulated portfolios, some linked to Webull's sandbox | Connected brokerage accounts (`lv_…`) and accounts tracked by hand |
| Orders | Simulated or sandbox | Schwab only, locked |
| Automation | Paper Automation | Live Automation, locked; it can observe |
| Server routes for accounts and orders | the existing paper routes | `/api/live/*` only |

- The server decides which environment an account belongs to. A paper id on a LIVE route, or the other way round, is refused.
- LIVE needs a password-protected profile and a signed-in session. A brokerage login belongs to the profile that connected it.
- Paper code cannot reach a live order route: one module may import the order transports, a test checks the imports, and a full paper run is tested with every lock open and the live transport raising on use.
- AI: the chat on a LIVE page only explains terms. It gets no account, holding or chart, but **what you type goes to the chat provider, DeepSeek by default**, so do not type amounts or account numbers there. The Analyzer's **My holdings** check is the only AI call about a LIVE account. It goes to OpenAI only, when you press the button, with tickers and whole percentages (share of the account, gain, price changes): never a balance, quantity, price, account name or id. No model or news is in the path of a live order.

## What each broker supports

| | Charles Schwab | Webull | Tracked by hand |
| --- | --- | --- | --- |
| Balances, positions, orders | Yes | Built, never tried at Webull yet; needs its approval of production access | You enter them, or import a CSV |
| Manual orders | Built, locked: buy stocks and single calls or puts, sell what is held, protective stops | The requests are built, but Webull accounts are still refused | Never |
| Automation | Built, locked: stocks and ETFs, long, whole shares, in and out on the same day | No | Never |
| Not supported | Short selling, writing options, spreads, fractional shares, orders outside regular hours, retirement accounts | Live orders | Orders |

Schwab has no practice environment, so its order code is tested only against a simulated broker.

## Signing in

- **Schwab:** `SCHWAB_CLIENT_ID` and `SCHWAB_CLIENT_SECRET` in `.env`, then **Connect Schwab** in the app. Schwab ends the sign-in after 7 days; sign in again before that. Signing in again keeps the activations. **Disconnect** and then **Connect** ends them.
- **Webull production accounts:** three lines in `.env` (`WEBULL_LIVE_READ_ENABLED=1`, `WEBULL_LIVE_APP_KEY`, `WEBULL_LIVE_APP_SECRET`), then **LIVE → Accounts → Sign in to Webull**. Webull sends a request to your phone; approve it within 5 minutes (Menu → Messages → OpenAPI Notifications → Check Now → Authorize). Bullward then connects and lists the accounts. Only your press sends a request, because Webull locks sign-ins for 24 hours after 100 that were not approved. A sign-in lasts at least 15 days; when it ends, the same button is there again. The sandbox keys are separate and are never used here.
- When you add an account you say whether it is taxable or a retirement account. Bullward cannot verify that. Retirement accounts stay read-only.

## Getting each broker ready

Your steps. None of them unlocks an order.

**Schwab** (the order code is finished and locked)

1. Sign in again before 7 days are over.
2. In the Schwab developer portal, open your app. It has to show `Ready For Use`, and its **Order Limit** must not be 0 or very low, or Schwab refuses orders.
3. In the same portal, save the "Accounts and Trading" specification of the individual Trader API, and read its terms. The order format here comes from other people's descriptions of it.
4. Check whether the account is cash or margin, and which options level it has.
5. After your next own trade there, say so: the rest of the read-only check needs one.

**Webull** (needs Webull's approval)

1. The account needs a value of at least $100.
2. On webull.com, not in the app, apply for the API service. The review takes 1 to 2 business days or more. Read the agreement for limits on automated orders.
3. Register one app with **Market Data** and **Trading**, with two-factor sign-in on. If a production key exists already, check whether it is this app before you make a new one: a reset ends the old key.
4. Put the key into `.env` yourself: `WEBULL_LIVE_READ_ENABLED=1`, `WEBULL_LIVE_APP_KEY=…`, `WEBULL_LIVE_APP_SECRET=…`. Webull allows one production key per user, so these are the same values as `WEBULL_API_KEY` and `WEBULL_API_SECRET` if those are set. Do not paste them into a chat. No restart is needed.
5. Decide whether to buy the OpenAPI market data. Subscriptions of the Webull app do not count for it.
6. Check whether the account is cash or margin, and which options level it has.

Then sign in on the LIVE page, as described above. "Webull denied access" after that means that the app has no Trading permission or is not approved yet. Webull does not say whether a new sign-in ends an older token of the same key; the older one is only used for Webull's market data (`WEBULL_ACCESS_TOKEN`).

## What is stored on this computer

| Data | Where | Kept |
| --- | --- | --- |
| Keys and secrets | `.env` | Until you remove them |
| Schwab sign-in | `backend/data/schwab-token.json`, readable only by you | Until the sign-in ends or is replaced |
| Webull live token (if you set it up) | `backend/data/webull-live-token.json` | Until you remove it |
| Raw account numbers and hashes | Memory only | Until the backend stops |
| Fingerprint key | `backend/data/broker-fingerprint.key` | Permanently; losing it means connecting again |
| How often a broker refused a sign-in | `backend/data/broker-rejections.json` | Until a sign-in works |
| The newest live order and the kill switch, to notice a restored backup | `backend/data/market-observations.live-ledger.json` | Kept, replaced with each order |
| Chats on LIVE pages | This browser, apart from the PAPER chats | Until you delete them |
| Account name, mask (`••1234`), fingerprint, class | Database | Archived, not deleted, on a disconnect |
| Balances, positions, orders read from the broker | Memory, about 30 seconds | Not saved |
| One total value per account and day | Database, on an explicit refresh | Kept |
| Orders prepared or sent through Bullward, with their history | Database | Kept as evidence |
| Live automation: runs, positions, events | Database | Kept as evidence |
| Live automation: decisions without an order | Database | 90 days |
| Accounts tracked by hand | Database | Holdings until you remove them; an archived account stays viewable |

None of the files is in Git. Disconnecting Schwab removes the account links and what is in memory. It keeps the sign-in, because market data uses it.

## The locks

**A manual buy** needs all of these, checked again at the moment of sending:

1. `LIVE_EXECUTION_ACTIVATION_ALLOWED` in the code. It is `False`.
2. `BULLWARD_LIVE_EXECUTION=1` in `.env`.
3. The account activated with typed words, after limits are set. New limits, or disconnecting and connecting again, end the activation.
4. Your confirmation of exactly this order, within a short time.
5. The kill switch released, and buying re-armed after a start, a kill or an activation.

**An automatic buy** needs 1, 2, 3 and 5, and in place of your confirmation:

6. `LIVE_AUTOMATION_ACTIVATION_ALLOWED` in the code. It is `False`.
7. `BULLWARD_LIVE_AUTOMATION=1` in `.env`.
8. The run armed with typed words. That lasts one session and ends with a restart, a kill, a pause or a change of settings.
9. A strategy that passes the full evidence bar for that ticker and interval. There is no override.

**You can always sell**, without a re-arm and after a kill. **Automation can not:** the kill switch stops its sales too, and only its stops at Schwab go on. One more rule for automation: when it has just taken a stop away to sell and you switch off number 7, it puts that one stop back at the same price, for no more shares than it covered. It sends nothing else then. If you want to sell at Schwab yourself, look for that stop first.

The limits form suggests $1,000 per order, $500 per market order, 10% of equity per position, 5 open orders, a 2% daily loss and no options. Nothing applies until you save it. Live automation starts with 0.25% risk per trade, 10% per position, a 1% loss per session, 3 buys and 3 losing trades in a row.

## Stopping it

| You want | Do this | Effect |
| --- | --- | --- |
| No more buys, now | **Pull the kill switch** in the bar of any LIVE page | Stops every live buy **and all automatic trading**: automation buys nothing and sells nothing, also not before the close. Asks Schwab to cancel **every open buy order of every account that was ever activated here, also ones you placed at Schwab yourself**. Orders that sell what you hold stay, stops included. **Every position that automation made is listed and marked**, with what protects it, so you can decide about each one. |
| The same without the app | `BULLWARD_LIVE_KILL_SWITCH=1` in `.env` | Stops every live buy and all automatic trading. Open buy orders stay at Schwab: cancel them there. |
| Automation off, manual trading stays | **All live automation off** on the Live Automation page | Ends every arming. A position it holds is still sold by its rules. |
| To take over one position | Type `HAND OVER` and the ticker | Automation sends nothing more for it. A stop that rests at Schwab stays there. |
| Everything sold | **Liquidate** on the LIVE Accounts page | Lists the positions, asks for typed words, **cancels every open order of the account, stops included**, then sells. If a sale is refused after that, the position has no stop. |
| The backend off | `python -m scripts.services stop` | Nothing is sent any more. **Orders at Schwab stay, software stops do not work.** |

If the app does not answer, act at Schwab directly, on its website or by phone. While the code locks are closed, the kill switch is saved but cancels nothing at Schwab, not even your own orders there: cancel those at Schwab. Any profile of this computer that may use LIVE can pull the switch and release it; after a release each account stays blocked for buys until its own profile re-arms it. **Automation sells by its rules again as soon as the switch is released.** To keep a position, take it over first.

The switch is for LIVE only. Paper Automation goes on; pause it on its own page.

## Known limits and remaining risks

- **An answer from Schwab can be lost.** The order is then marked unknown, new buys on that account stop, and nothing is sent again by itself. You settle it on the LIVE Accounts page.
- **Schwab's position list may lag behind its order list.** The delay is not measured yet. Bullward assumes up to 133 seconds and refuses a sale it cannot prove during that time.
- **Automation's stop at Schwab is placed after the buy fills,** so there are some seconds without one. Only that first stop rests at Schwab. Trailing stops, targets and the exit before the close need Bullward to run.
- **A stop is not a guaranteed price.** A gap or a halt can lose more than the planned risk.
- **An order placed elsewhere in a ticker that automation holds** makes it lose track of the position on purpose, and it stops acting for it. Its own stop may then still be open at Schwab: the alert names it, and you cancel it there if you hold fewer shares.
- **Options that expire the same day** have no automatic live exit. The ticket warns and the app alerts, you close them.
- **A stop can be missing for a moment.** Automation has to cancel its stop before it can sell. When the sale is refused then, the stop goes back at once, also while a clock error blocks every sale. It cannot go back while Schwab does not answer, lists only a part of the orders, refuses it, or already trades below the stop price. An alert says so.
- **Reviews:** the live code was written and reviewed by different Claude models while Codex and Gemini were out of quota. One review by another model family is recommended before any unlock.

## Restoring a backup of the database

A backup does not know what happened after it was made: orders sent since then, the positions automation held, a kill switch pulled later. Bullward keeps the newest order it sent and the state of the kill switch in a small file beside the database and named after it, `backend/data/market-observations.live-ledger.json` (no account data). When the database is older than that file, it starts with the **kill switch pulled** and says why. Then look at the positions, open orders and stops at Schwab, and release the switch when they are right. Automation no longer knows a position it held, so that position is yours. **Leave this file where it is and put the backup back under the database's own name**; otherwise a restore is not noticed.

## Before any unlock

1. The real-money checklist in `AGENTS.md`: several weeks of paper results that meet your bar, limits enforced by the server, a tested kill switch, your explicit confirmation.
2. Your decisions for manual and for automatic trading (Gates E and F, `docs/design-pipeline.md`).
3. The rest of the read-only check at Schwab, after your next own trade there: the delay between fills and positions, times of fills, shapes of orders.
4. A review by Codex or Gemini.
5. A first real order in the smallest size, with you present.
