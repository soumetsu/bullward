# Webull market data

## Linked paper account and option permissions

The [account API](https://developer.webull.com/apis/docs/trade-api/account/) returned several sandbox accounts. The app selects only a unique Individual Cash account and checks its fingerprint before routing. The local profile is an organizational boundary on this single-user workstation. Keep the service on localhost. The [Webull icon](https://www.webull.com/favicon.ico) is stored locally for identification.

Balances, positions and recent orders refresh roughly every 30 seconds. Check the last successful sync time. A failed read keeps the last snapshot. The app checks the account again before submission. Only long USD equities and standard US options are supported. A full 100-position response stops sync to avoid using a partial account. The recent history window is limited. Resolve outstanding orders in Webull. An ambiguous submission blocks another until Webull confirms the outcome.

The chain uses [contract listings](https://developer.webull.com/apis/docs/reference/option-contract-list/) and [snapshots](https://developer.webull.com/apis/docs/reference/option-snapshot/). Production US_OPTION access was denied on December 10. Sandbox SPY snapshots reported a 15-minute delay. Enabling the production OpenAPI options entitlement would allow production snapshots. Underlying stock prices and option quotes can have different timestamps. The expiration menu samples nearby strikes over 90 days with bounded pagination. Use an exact date for another expiry. IV history is the last 48 observed samples per contract. Missing data stays blank. Rate limits or inactive contracts can leave gaps.

[Webull option orders](https://developer.webull.com/apis/docs/trade-api/options/) use one standard 100-share leg. No short writing, multi-leg execution or local exercise and assignment. Local marks use the last available bid and can become stale. Daily return includes option premiums and marked contracts. Overnight holdings need a saved pre-session mark. Missing history can leave daily returns unavailable. Overall value includes marked contracts. Webull supplies its own daily change and open P&L.

## Chart history and live access

Both charts default to **All sessions**. They retain completed candles across closures and restarts. Use **Trading session** to isolate premarket, regular, after-hours or overnight. The displayed time identifies the latest available bar. A quiet or closed market can leave it unchanged.

- [Production chart](http://127.0.0.1:5175/?source=live) uses production Webull observations and saved connector history. On December 7, the subscription recheck at 09:50 Eastern still returned HTTP 403 for snapshots and all four candle sessions. A connector import brought saved history through the 09:40 Eastern minute. The connector does not continuously update this chart.
- [PaperTrade chart](http://127.0.0.1:5175/?source=live&feed=paper) uses the [sandbox host](https://developer.webull.com/apis/docs/AI-friendly-Resources/skills/). It requests completed minutes about once a minute while viewed. Its separate local database keeps sandbox prices out of portfolio marks, decisions, replay and fills. Indicators work here. Sandbox data can be delayed or synthetic.
- On **Technical**, press **Check PaperTrade**, or run `python -m backend.webull --paper-check`. This reads the [sandbox account list](https://developer.webull.com/apis/docs/trade-api/account/) and a small AAPL sample. It shows counts, timestamps and sanitized errors. No account identifiers are displayed and no orders are sent.

Open **Live chart** at http://127.0.0.1:5175/?source=live. Choose **Trading session** and use the existing range and candle interval controls. Times are UTC. Daily aggregation makes one candle per selected session. The existing exchange calendar covers 2026. Session VWAP remains regular-hours only.

The connected Webull tool supplied 6,937 AAPL one-minute OHLCV bars for November 30 through December 4 trading dates. The local SQLite cache retains these across restarts. The desktop connector has independent access. It cannot continuously refresh the standalone FastAPI process. The signed OpenAPI calls using this project's local credentials still returned HTTP 403 on December 6. Confirm **Advanced Quotes → My Permission** on the account associated with the OpenAPI application. See [Webull's permission FAQ](https://developer.webull.com/apis/docs/market-data-api/faq/).

**Refresh Webull** requests another direct check. With permission, the backend requests up to 1,200 recent minute bars per session using the signed [batch bars request](https://github.com/webull-inc/webull-openapi-python-sdk/blob/HEAD/webull/data/request/get_batch_historical_bars_request.py). It polls roughly once per minute after success and backs off on access failures. The separate snapshot poll supplies developing regular-session observations. Completed provider bars take priority for overlapping chart minutes. Missing minutes are left empty. The displayed latest timestamp is the start of the newest candle.

For another local import, save a Webull tool export outside Git with a top-level AAPL symbol and result array of minute bars. Each row needs time with timezone, trading_session and OHLC prices. Volume is optional. Run `python -m scripts.import_webull_bars PATH`. Repeated identical bars are skipped. A fresh checkout contains no private history.

Imported candles carry their actual acquisition times. Manual **Ask about chart** can inspect them retrospectively. Automated decisions can only use versions already available at their cutoff. Historical downloads never create fills, replay receipts or historical account activity. Replay and the receipt-based backtest still require actual recordings.

## Direct credentials

The application name in Webull is a label. The local variable names below must match the backend. Keep each key paired with its own secret and environment. This example contains placeholders only.

```dotenv
# Production market data
WEBULL_API_KEY=production_key_here
WEBULL_API_SECRET=production_secret_here
# Only when token verification is required
WEBULL_ACCESS_TOKEN=verified_production_token_here

# Separate PaperTrade credentials for sandbox reads and simulated orders
WEBULL_PAPER_API_KEY=paper_key_here
WEBULL_PAPER_API_SECRET=paper_secret_here
# Only if required by the sandbox
WEBULL_PAPER_ACCESS_TOKEN=verified_paper_token_here
```

Local stock simulation needs no PaperTrade key. The chain uses sandbox contract listings. Sandbox prices can be delayed or synthetic. The second pair does not grant production quote permissions. See [Webull environments](https://developer.webull.com/apis/docs/authentication/IndividualApplicationAPI/).

Bullward polls the [US stock snapshot endpoint](https://developer.webull.com/apis/docs/reference/snapshot/) for AAPL about every five seconds. It has no production brokerage order route. The REST backend uses the [Webull signature format](https://developer.webull.com/apis/docs/authentication/signature/) over HTTPS. The optional `INVEST_WEBULL_STREAM=1` path uses the installed Webull SDK, but refuses to connect unless this checkout already has an explicitly verified SDK token.

1. Supply `WEBULL_API_KEY` and `WEBULL_API_SECRET` through backend environment variables or the ignored root `.env`. Use the production OpenAPI app credentials. Keep them out of browser code, Git and recordings.
2. Run `python -m backend.webull AAPL`. This fetches one snapshot without writing market data. If Webull specifically requests a token, intentionally run `python -m scripts.verify_webull`. The helper warns before creating a token because creation triggers a phone request. Approve only that request in Webull under Menu → Messages → OpenAPI Notifications within five minutes. The helper saves the verified REST token in the ignored `.env` and the SDK's three-line token in this checkout's ignored `.bullward-local/webull-openapi/` directory. `scripts.check_webull`, feed comparison, application startup, and ordinary SDK stream connection never create or check a token. See [Webull verification](https://developer.webull.com/apis/docs/authentication/token/).
3. Retry the snapshot. On December 6 the phone check succeeded, then the snapshot returned HTTP 403 `MARKET_DATA_NOT_SUBSCRIBED`. Check the US stock snapshot entitlement for this OpenAPI app with Webull. Phone authentication and quote permission are separate. No subscription was changed. After access changes, restart FastAPI or wait up to 15 minutes for the next permission retry.
4. With access, check **Live chart** during a regular session. Compare the source time, price and UTC receipt against SQLite. A successful weekend response can contain an old trade. Run `python -m scripts.check_webull` for local controlled checks.

The snapshot recorder stores normalized last price, market time, receipt time and cumulative volume when supplied. Identical snapshots keep their first receipt. Polling can miss trades, extrema and volume timing. Unknown volume stays blank without a usable baseline. There is no Yahoo fallback or brokerage connection. Existing Yahoo rows remain selectable as a separate archive. Portfolio marks use the latest available Webull snapshot or completed candle. Without a mark, Dashboard estimates open positions at cost and flags unavailable changes.
