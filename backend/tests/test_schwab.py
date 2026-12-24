"""Schwab Trader API: OAuth, token store, refresh, status, chain normalization, builders, gating. No network."""
import asyncio
import io
import json
import logging
import os
import stat
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from backend import schwab
from backend.schwab import httpx
from backend.timeframes import EASTERN

CLIENT_ID = "APPKEY-client-id-0123456789abcdef"
SECRET = "APPSECRET-very-secret-value-42"
ACCESS = "ACCESS-token-value-abcdefghijklmnop"
REFRESH = "REFRESH-token-value-qrstuvwxyz0123"
T0 = 1_800_000_000.0  # fixed fake epoch


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


def token_body(access=ACCESS, refresh=REFRESH, expires=1800):
    return {"access_token": access, "refresh_token": refresh, "token_type": "Bearer", "expires_in": expires,
            "scope": "api", "id_token": "IDTOKEN-xyz-0000000000"}


class Handler:
    """Async MockTransport handler that records requests."""

    def __init__(self, routes, delay=0.0):
        self.routes, self.delay, self.requests = routes, delay, []

    async def __call__(self, request):
        self.requests.append(request)
        if self.delay:
            await asyncio.sleep(self.delay)
        for path, reply in self.routes.items():
            if request.url.path == path:
                return reply(request) if callable(reply) else reply
        return httpx.Response(404, json={"error": "not found"})


ENV = {"SCHWAB_CLIENT_ID": CLIENT_ID, "SCHWAB_CLIENT_SECRET": SECRET, "SCHWAB_CALLBACK_URL": "https://127.0.0.1:8182",
       "SCHWAB_ACCOUNT_HASH": ""}


class SchwabCase(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, ENV)
        self.env.start()
        self.dir = TemporaryDirectory()
        self.path = Path(self.dir.name) / "data" / "schwab-token.json"
        self.clock = Clock()

    def tearDown(self):
        self.env.stop()
        self.dir.cleanup()
        schwab.set_client(None)

    def client(self, handler=None):
        transport = httpx.MockTransport(handler) if handler else None
        return schwab.SchwabClient(clock=self.clock, transport=transport, path=self.path)

    def logged_in(self, handler=None, access_left=1500.0, refresh_left=6 * 86400.0):
        schwab.write_token_file(self.path, {
            "access_token": ACCESS, "refresh_token": REFRESH, "access_expires_at": self.clock.now + access_left,
            "refresh_issued_at": self.clock.now + refresh_left - schwab.REFRESH_TTL,
            "refresh_expires_at": self.clock.now + refresh_left})
        return self.client(handler)

    def assertNoSecrets(self, text):
        for value in (CLIENT_ID, SECRET, ACCESS, REFRESH, "NEWACCESS", "NEWREFRESH", "IDTOKEN"):
            self.assertNotIn(value, text)


def redirect(login_url):
    """Where Schwab sends the browser after that login."""
    return "https://127.0.0.1:8182/?code=abc&state=" + parse_qs(urlsplit(login_url).query)["state"][0]


class OAuthTests(SchwabCase):
    def test_authorize_url(self):
        url = self.client().authorize_url()
        parts = urlsplit(url)
        self.assertEqual(f"{parts.scheme}://{parts.netloc}{parts.path}", "https://api.schwabapi.com/v1/oauth/authorize")
        q = parse_qs(parts.query)
        self.assertEqual(q["client_id"], [CLIENT_ID])
        self.assertEqual(q["redirect_uri"], ["https://127.0.0.1:8182"])
        self.assertEqual(q["response_type"], ["code"])
        self.assertTrue(q["state"][0])

    def test_callback_fallback_rules(self):
        for bad in ("http://127.0.0.1:8182", "https://localhost:8182", "https://127.0.0.1:8182/"):
            with patch.dict(os.environ, {"SCHWAB_CALLBACK_URL": bad}):
                self.assertEqual(schwab.callback_url(), "https://127.0.0.1")
        with patch.dict(os.environ, {"SCHWAB_CALLBACK_URL": ""}):
            self.assertEqual(schwab.callback_url(), "https://127.0.0.1:8182")

    def test_unconfigured(self):
        with patch.dict(os.environ, {"SCHWAB_CLIENT_ID": "", "SCHWAB_CLIENT_SECRET": ""}):
            status = self.client().status()
            self.assertEqual(status["state"], "unconfigured")
            self.assertFalse(status["configured"])
            self.assertIsNone(status["auth_url"])
            with self.assertRaises(schwab.SchwabError):
                self.client().authorize_url()

    def test_code_exchange_from_redirect_url(self):
        handler = Handler({"/v1/oauth/token": httpx.Response(200, json=token_body())})
        client = self.client(handler)
        state = parse_qs(urlsplit(client.authorize_url()).query)["state"][0]
        status = asyncio.run(client.authorize(f"https://127.0.0.1:8182/?code=C0DE%40abc&session=s1&state={state}"))
        self.assertEqual(status["state"], "ok")
        self.assertTrue(status["authorized"])
        self.assertEqual(status["refresh_days_left"], 7.0)
        request = handler.requests[0]
        self.assertEqual(request.method, "POST")
        form = parse_qs(request.content.decode())
        self.assertEqual(form, {"grant_type": ["authorization_code"], "code": ["C0DE@abc"],
                                "redirect_uri": ["https://127.0.0.1:8182"]})
        self.assertTrue(request.headers["authorization"].startswith("Basic "))
        stored = json.loads(self.path.read_text())
        self.assertEqual(stored["access_token"], ACCESS)
        self.assertEqual(stored["access_expires_at"], T0 + 1800)
        self.assertEqual(stored["refresh_expires_at"], T0 + 7 * 86400)
        self.assertNoSecrets(json.dumps(status))

    def test_bad_redirects(self):
        handler = Handler({"/v1/oauth/token": httpx.Response(200, json=token_body())})
        client = self.client(handler)
        for url in ("https://127.0.0.1:8182/?session=1", "https://evil.example/?code=x",
                    "https://127.0.0.1:8182/?error=access_denied", "https://127.0.0.1:8182/?code=x&state=forged",
                    "https://127.0.0.1:8182/?code=x", "https://127.0.0.1:8182/?code=x&state="):
            with self.assertRaises(schwab.SchwabError) as ctx:
                asyncio.run(client.authorize(url))
            self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(handler.requests, [])
        self.assertFalse(self.path.exists())

    def test_a_late_401_does_not_touch_a_newer_login(self):
        client = self.logged_in(Handler({}))

        def rejected(request):
            client.complete(client._token_record(token_body("NEWACCESS", "NEWREFRESH"), T0, refresh_issued=T0))
            return httpx.Response(401)
        client.transport = httpx.MockTransport(Handler({"/marketdata/v1/quotes": rejected}))
        with self.assertRaises(schwab.SchwabError):
            asyncio.run(client.request("GET", "/marketdata/v1/quotes"))
        self.assertEqual(client.access_expires_at(), T0 + 1800)

    def test_a_refresh_notices_a_new_login_with_the_same_refresh_token(self):
        for reply in (httpx.Response(200, json=token_body("STALEACCESS")), httpx.Response(401, json={"error": "invalid_grant"})):
            client = self.logged_in(Handler({}), access_left=0)

            def answer(request, client=client, reply=reply):
                client.complete(client._token_record(token_body("NEWACCESS"), T0, refresh_issued=T0))
                return reply
            client.transport = httpx.MockTransport(Handler({"/v1/oauth/token": answer}))
            if reply.status_code == 200:
                self.assertEqual(asyncio.run(client.access_token()), "NEWACCESS")
            else:
                with self.assertRaises(schwab.SchwabError):
                    asyncio.run(client.access_token())
            self.assertEqual(client.state(), "ok")
            self.assertEqual(json.loads(self.path.read_text())["access_token"], "NEWACCESS")

    def test_rejected_exchange_error_is_sanitized(self):
        handler = Handler({"/v1/oauth/token": httpx.Response(400, json={"error": "invalid_grant",
                                                                         "error_description": f"bad {SECRET}"})})
        client = self.client(handler)
        with self.assertRaises(schwab.SchwabError) as ctx:
            asyncio.run(client.authorize(redirect(client.authorize_url())))
        self.assertIn("invalid_grant", str(ctx.exception))
        self.assertNoSecrets(str(ctx.exception))


class TokenStoreTests(SchwabCase):
    def test_atomic_write_and_permissions(self):
        schwab.write_token_file(self.path, {"a": 1})
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        schwab.write_token_file(self.path, {"a": 2})
        self.assertEqual(json.loads(self.path.read_text()), {"a": 2})
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["schwab-token.json"])  # no temp leftovers

    def test_failed_write_keeps_previous_file(self):
        schwab.write_token_file(self.path, {"a": 1})
        with self.assertRaises(TypeError):
            schwab.write_token_file(self.path, {"a": object()})
        self.assertEqual(json.loads(self.path.read_text()), {"a": 1})
        self.assertEqual(len(list(self.path.parent.iterdir())), 1)

    def test_loose_permissions_tightened_on_read(self):
        schwab.write_token_file(self.path, {"a": 1})
        os.chmod(self.path, 0o644)
        schwab.read_token_file(self.path)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_default_path_is_gitignored_location(self):
        with patch.dict(os.environ, {"SCHWAB_TOKEN_PATH": ""}):
            self.assertEqual(schwab.token_path().parts[-3:], ("backend", "data", "schwab-token.json"))
        gitignore = (Path(__file__).resolve().parents[2] / ".gitignore").read_text()
        self.assertIn("/backend/data/schwab-token.json", gitignore)


class StateMachineTests(SchwabCase):
    def test_needs_login_without_token(self):
        self.assertEqual(self.client().status()["state"], "needs_login")

    def test_ok_expiring_expired(self):
        client = self.logged_in(refresh_left=7 * 86400)
        self.assertEqual(client.state(), "ok")
        self.clock.now += 6 * 86400 + 3600  # 23 h left
        status = client.status()
        self.assertEqual(status["state"], "expiring")
        self.assertTrue(status["authorized"])
        self.assertLess(status["refresh_days_left"], 1)
        self.clock.now += 86400
        status = client.status()
        self.assertEqual(status["state"], "expired")
        self.assertFalse(status["authorized"])
        self.assertEqual(status["refresh_days_left"], 0)
        with self.assertRaises(schwab.SchwabError):
            asyncio.run(client.access_token())

    def test_status_shape(self):
        status = self.logged_in().status()
        self.assertEqual(set(status), {"configured", "authorized", "state", "access_expires_at", "refresh_expires_at",
                                       "refresh_days_left", "live_orders_enabled", "auth_url"})
        self.assertTrue(status["access_expires_at"].endswith("Z"))
        self.assertEqual(status["auth_url"], "/api/schwab/login")
        self.assertFalse(status["live_orders_enabled"])
        self.assertNoSecrets(json.dumps(status) + repr(self.logged_in()))


class RefreshTests(SchwabCase):
    def test_fresh_token_needs_no_network(self):
        handler = Handler({})
        self.assertEqual(asyncio.run(self.logged_in(handler).access_token()), ACCESS)
        self.assertEqual(handler.requests, [])

    def test_single_flight_refresh(self):
        handler = Handler({"/v1/oauth/token": httpx.Response(200, json=token_body("NEWACCESS-0000", REFRESH))},
                          delay=0.05)
        client = self.logged_in(handler, access_left=60)

        async def many():
            return await asyncio.gather(*(client.access_token() for _ in range(8)))

        self.assertEqual(asyncio.run(many()), ["NEWACCESS-0000"] * 8)
        self.assertEqual(len(handler.requests), 1)
        form = parse_qs(handler.requests[0].content.decode())
        self.assertEqual(form, {"grant_type": ["refresh_token"], "refresh_token": [REFRESH]})
        stored = json.loads(self.path.read_text())
        self.assertEqual(stored["access_expires_at"], T0 + 1800)
        self.assertEqual(stored["refresh_expires_at"], T0 + 6 * 86400)  # refresh does not extend the 7-day window
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_rotated_refresh_token_restarts_window(self):
        handler = Handler({"/v1/oauth/token": httpx.Response(200, json=token_body("NEWACCESS-1", "NEWREFRESH-1"))})
        client = self.logged_in(handler, access_left=0)
        asyncio.run(client.access_token())
        self.assertEqual(json.loads(self.path.read_text())["refresh_expires_at"], T0 + 7 * 86400)

    def test_rejected_refresh_marks_expired(self):
        handler = Handler({"/v1/oauth/token": httpx.Response(400, json={"error": "invalid_grant"})})
        client = self.logged_in(handler, access_left=0)
        with self.assertRaises(schwab.SchwabError):
            asyncio.run(client.access_token())
        self.assertEqual(client.status()["state"], "expired")


SPY_CALL = {"putCall": "CALL", "symbol": "SPY   261218C00600000", "bid": 5.1, "ask": 5.2, "last": 5.15, "mark": 5.15,
            "bidSize": 12, "askSize": 30, "totalVolume": 1234, "openInterest": 5678, "volatility": 18.5,
            "delta": 0.52, "gamma": 0.031, "theta": -0.21, "vega": 0.33, "rho": 0.05, "netChange": 0.4,
            "quoteTimeInLong": 1_800_000_000_500, "tradeTimeInLong": 1_799_999_999_000, "multiplier": 100.0,
            "isDelayed": False, "daysToExpiration": 2, "inTheMoney": True}
SPY_PUT = dict(SPY_CALL, putCall="PUT", symbol="SPY   261218P00600000", delta=-0.48, volatility=-999.0,
               gamma="NaN", inTheMoney=False)
FAR = dict(SPY_CALL, symbol="SPY   261218C00700000")
ADJUSTED = dict(SPY_CALL, symbol="SPY1  261218C00600000", multiplier=10.0)
CHAIN = {"symbol": "SPY", "status": "SUCCESS", "underlyingPrice": 601.0,
         "underlying": {"last": 601.0, "bid": 600.99, "ask": 601.01, "quoteTime": 1_800_000_000_100, "delayed": False},
         "callExpDateMap": {"2026-12-18:2": {"600.0": [SPY_CALL], "700.0": [FAR]}},
         "putExpDateMap": {"2026-12-18:2": {"600.0": [SPY_PUT, ADJUSTED]}}}


class MarketDataTests(SchwabCase):
    def test_chain_normalization_with_greeks(self):
        data = schwab.normalize_chain(CHAIN, expiry="2026-12-18", count=1, received_ms=1_800_000_001_000)
        self.assertEqual(data["spot"], 601.0)
        self.assertEqual(data["spot_time"], 1_800_000_000_100)
        self.assertEqual([c["symbol"] for c in data["contracts"]], ["SPY261218C00600000", "SPY261218P00600000"])
        call, put = data["contracts"]
        self.assertEqual((call["kind"], call["strike"], call["expiry"], call["underlying"]),
                         ("CALL", 600.0, "2026-12-18", "SPY"))
        for key, value in dict(bid=5.1, ask=5.2, bid_size=12, ask_size=30, last=5.15, volume=1234, open_interest=5678,
                               delta=0.52, gamma=0.031, theta=-0.21, vega=0.33, rho=0.05, imp_vol=0.185,
                               quote_time_ms=1_800_000_000_500, recv_ts_ms=1_800_000_001_000, quote_age_ms=500,
                               time=1_800_000_000_500, delay=0, source="Schwab",
                               schwab_symbol="SPY   261218C00600000").items():
            self.assertEqual(call[key], value, key)
        self.assertEqual(put["delta"], -0.48)
        self.assertIsNone(put["imp_vol"])
        self.assertIsNone(put["gamma"])

    def test_delayed_quotes_are_marked(self):
        body = dict(CHAIN, callExpDateMap={"2026-12-18:2": {"600.0": [dict(SPY_CALL, isDelayed=True)]}}, putExpDateMap={})
        data = schwab.normalize_chain(body, expiry="2026-12-18")
        self.assertTrue(data["delayed"])
        self.assertEqual(data["contracts"][0]["delay"], 15)

    def test_chain_and_quotes_over_mock_transport(self):
        quotes = {"SPY": {"assetMainType": "EQUITY", "symbol": "SPY", "realtime": True,
                          "quote": {"bidPrice": 600.9, "askPrice": 601.1, "bidSize": 3, "askSize": 4, "lastPrice": 601,
                                    "quoteTime": 1_800_000_000_000, "tradeTime": 1_800_000_000_000, "totalVolume": 9}},
                  "SPY   261218C00600000": {"assetMainType": "OPTION", "symbol": "SPY   261218C00600000",
                                            "realtime": True,
                                            "quote": {"bidPrice": 5.1, "askPrice": 5.2, "bidSize": 1, "askSize": 2,
                                                      "lastPrice": 5.15, "quoteTime": 1_800_000_000_000,
                                                      "delta": 0.5, "volatility": 20.0, "openInterest": 7}}}
        handler = Handler({"/marketdata/v1/expirationchain": httpx.Response(200, json={"expirationList": [
                               {"expirationDate": "2026-12-16", "standard": True},
                               {"expirationDate": "2026-12-18", "standard": True}]}),
                           "/marketdata/v1/chains": httpx.Response(200, json=CHAIN),
                           "/marketdata/v1/quotes": httpx.Response(200, json=quotes)})
        client = self.logged_in(handler)

        async def run():
            chain = await client.chain("SPY", count=1, today=datetime(2026, 12, 16).date())
            got = await client.quotes(["SPY", "SPY261218C00600000"])
            await client.aclose()
            return chain, got

        chain, got = asyncio.run(run())
        self.assertEqual(chain["expiry"], "2026-12-18")  # next expiry after today, as option_chain.chain does
        self.assertEqual(chain["dates"], ["2026-12-16", "2026-12-18"])
        chain_request = handler.requests[1]
        self.assertEqual(chain_request.headers["authorization"], f"Bearer {ACCESS}")
        params = dict(chain_request.url.params)
        self.assertEqual((params["symbol"], params["fromDate"], params["toDate"], params["strikeCount"]),
                         ("SPY", "2026-12-18", "2026-12-18", "1"))
        self.assertEqual(dict(handler.requests[2].url.params)["symbols"], "SPY,SPY   261218C00600000")
        self.assertEqual(got["SPY"]["bid_size"], 3)
        self.assertEqual(got["SPY261218C00600000"]["imp_vol"], 0.2)
        self.assertEqual(got["SPY261218C00600000"]["open_interest"], 7)

    def test_not_authorized_raises_clear_error(self):
        with self.assertRaises(schwab.SchwabError) as ctx:
            asyncio.run(self.client(Handler({})).chain("SPY"))
        self.assertIn("login required", str(ctx.exception))

    def test_http_errors_are_sanitized(self):
        handler = Handler({"/marketdata/v1/quotes": httpx.Response(500, text=f"boom {ACCESS} {SECRET}")})
        with self.assertRaises(schwab.SchwabError) as ctx:
            asyncio.run(self.logged_in(handler).quotes(["SPY"]))
        self.assertNoSecrets(str(ctx.exception))

    def test_market_data_leaves_requests_for_orders(self):
        calls = []

        def answer(request):
            calls.append(request.url.path)
            return httpx.Response(200, json={})
        client = self.logged_in(answer)
        for _ in range(schwab.RATE_LIMIT - schwab.RATE_RESERVE - 1):
            client.limiter.reserve()
        asyncio.run(client.quotes(["AAPL"]))
        asyncio.run(client.quotes(["AAPL"]))        # without live automation all 120 are there
        calls.clear()
        client.limiter.kept = schwab.RATE_RESERVE
        with self.assertRaises(schwab.SchwabError):
            asyncio.run(client.quotes(["AAPL"]))
        asyncio.run(client.quotes(["AAPL"], for_order=True))
        asyncio.run(client.request("GET", schwab.USER_PREFERENCE_PATH))
        self.assertEqual(calls, ["/marketdata/v1/quotes", "/trader/v1/userPreference"])
        self.assertEqual(client.limiter.remaining, schwab.RATE_RESERVE - 3)

    def test_rate_limiter(self):
        clock = Clock(0.0)
        limiter = schwab.RateLimiter(limit=3, window=60, clock=clock)
        self.assertEqual([limiter.reserve() for _ in range(3)], [0, 0, 0])
        self.assertEqual(limiter.reserve(), 60)
        with self.assertRaises(schwab.SchwabError) as ctx:
            asyncio.run(limiter.acquire(max_wait=1))
        self.assertEqual(ctx.exception.status, 429)
        clock.now = 60
        self.assertEqual(limiter.reserve(), 0)


NOW = datetime(2026, 12, 16, 10, 0, tzinfo=EASTERN)
CALL = "SPY261218C00600000"


STREAMER_INFO = {"streamerSocketUrl": "wss://streamer.example.invalid/ws", "schwabClientCustomerId": "CUST-1234",
                 "schwabClientCorrelId": "CORR-5678", "schwabClientChannel": "N9", "schwabClientFunctionId": "APIAPP"}


class StreamHelperTests(SchwabCase):
    def test_streamer_info_from_user_preference(self):
        for body in ({"accounts": [{"accountNumber": "123"}], "streamerInfo": [STREAMER_INFO]},
                     [{"streamerInfo": [dict(STREAMER_INFO, extra="ignored")]}]):
            handler = Handler({"/trader/v1/userPreference": httpx.Response(200, json=body)})
            info = asyncio.run(self.logged_in(handler).streamer_info())
            self.assertEqual(info, STREAMER_INFO)
            self.assertEqual(handler.requests[0].headers["Authorization"], f"Bearer {ACCESS}")

    def test_streamer_info_validation(self):
        bad = ({"streamerInfo": []}, {"streamerInfo": [dict(STREAMER_INFO, schwabClientChannel="")]},
               {"streamerInfo": [dict(STREAMER_INFO, streamerSocketUrl="ws://plain.invalid")]}, ["nope"])
        for body in bad:
            handler = Handler({"/trader/v1/userPreference": httpx.Response(200, json=body)})
            with self.assertRaises(schwab.SchwabError):
                asyncio.run(self.logged_in(handler).streamer_info())

    def test_streamer_info_requires_login_without_network(self):
        handler = Handler({})
        with self.assertRaises(schwab.SchwabError) as ctx:
            asyncio.run(self.client(handler).streamer_info())
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(handler.requests, [])

    def test_level_one_quotes_shape(self):
        quotes = {"AAPL": {"assetMainType": "EQUITY", "symbol": "AAPL", "realtime": True,
                           "quote": {"bidPrice": 199.5, "askPrice": 199.6, "bidSize": 3.0, "askSize": 4,
                                     "lastPrice": 199.55, "quoteTime": 1_800_000_000_005,
                                     "tradeTime": 1_800_000_000_000, "totalVolume": 1234}}}
        handler = Handler({"/marketdata/v1/quotes": httpx.Response(200, json=quotes)})
        got = asyncio.run(self.logged_in(handler).level_one_quotes(["aapl"]))["AAPL"]
        for key in schwab.L1_KEYS:
            self.assertIn(key, got)
        self.assertEqual((got["symbol"], got["bid"], got["ask"], got["bid_size"], got["ask_size"], got["last"],
                          got["quote_time_ms"], got["trade_time_ms"], got["volume"], got["delayed"]),
                         ("AAPL", 199.5, 199.6, 3, 4, 199.55, 1_800_000_000_005, 1_800_000_000_000, 1234, False))
        self.assertIsInstance(got["bid_size"], int)
        self.assertIsInstance(got["recv_ts_ms"], int)

    def test_access_expiry_and_invalidate(self):
        client = self.logged_in(access_left=900)
        self.assertEqual(client.access_expires_at(), self.clock.now + 900)
        client.invalidate_access()
        self.assertIsNone(client.access_expires_at())
        # In-memory only (like request()'s 401 path); the token file is untouched until the refresh writes it.
        self.assertEqual(self.client().access_expires_at(), self.clock.now + 900)
        self.assertNoSecrets(repr(client))


class BuilderTests(unittest.TestCase):
    def test_single_option(self):
        order = schwab.build_single_option(CALL, "BUY_TO_OPEN", 2, 5.155, now=NOW)
        self.assertEqual(order.payload, {
            "orderType": "LIMIT", "session": "NORMAL", "duration": "DAY", "orderStrategyType": "SINGLE",
            "complexOrderStrategyType": "NONE", "price": "5.16",
            "orderLegCollection": [{"instruction": "BUY_TO_OPEN", "quantity": 2,
                                    "instrument": {"symbol": "SPY   261218C00600000", "assetType": "OPTION"}}]})
        self.assertFalse(order.meta["zero_dte"])

    def test_otoco_exact_json(self):
        order = schwab.build_otoco(CALL, 1, "5.00", "7.50", "4.00", now=NOW)
        leg = lambda instr: [{"instruction": instr, "quantity": 1,
                              "instrument": {"symbol": "SPY   261218C00600000", "assetType": "OPTION"}}]
        self.assertEqual(order.payload, {
            "orderStrategyType": "TRIGGER", "session": "NORMAL", "duration": "DAY", "orderType": "LIMIT",
            "complexOrderStrategyType": "NONE", "price": "5.00", "orderLegCollection": leg("BUY_TO_OPEN"),
            "childOrderStrategies": [{"orderStrategyType": "OCO", "childOrderStrategies": [
                {"orderStrategyType": "SINGLE", "session": "NORMAL", "duration": "DAY", "orderType": "LIMIT",
                 "price": "7.50", "orderLegCollection": leg("SELL_TO_CLOSE")},
                {"orderStrategyType": "SINGLE", "session": "NORMAL", "duration": "DAY", "orderType": "STOP",
                 "stopPrice": "4.00", "orderLegCollection": leg("SELL_TO_CLOSE")}]}]})
        self.assertEqual(order.meta["max_loss"], 100.0)
        self.assertEqual(order.meta["max_gain"], 250.0)

    def test_otoco_validation(self):
        with self.assertRaises(ValueError):
            schwab.build_otoco(CALL, 1, 5, 4, 6, now=NOW)  # long with target below entry
        with self.assertRaises(ValueError):
            schwab.build_otoco(CALL, 1, 5, 6, 4, instruction="SELL_TO_OPEN", now=NOW)
        short = schwab.build_otoco(CALL, 1, 5, 4, 6, instruction="SELL_TO_OPEN", now=NOW)
        exits = short.payload["childOrderStrategies"][0]["childOrderStrategies"]
        self.assertEqual({e["orderLegCollection"][0]["instruction"] for e in exits}, {"BUY_TO_CLOSE"})

    def test_vertical_exact_json(self):
        order = schwab.build_vertical("SPY261218C00600000", "SPY261218C00605000", 3, 2.1, now=NOW)
        self.assertEqual(order.payload, {
            "orderType": "NET_DEBIT", "session": "NORMAL", "price": "2.10", "duration": "DAY",
            "orderStrategyType": "SINGLE", "complexOrderStrategyType": "VERTICAL",
            "orderLegCollection": [
                {"instruction": "BUY_TO_OPEN", "quantity": 3,
                 "instrument": {"symbol": "SPY   261218C00600000", "assetType": "OPTION"}},
                {"instruction": "SELL_TO_OPEN", "quantity": 3,
                 "instrument": {"symbol": "SPY   261218C00605000", "assetType": "OPTION"}}]})
        self.assertEqual((order.meta["max_loss"], order.meta["max_gain"]), (630.0, 870.0))
        credit = schwab.build_vertical("SPY261218P00595000", "SPY261218P00600000", 1, 1.25, now=NOW)
        self.assertEqual(credit.payload["orderType"], "NET_CREDIT")
        self.assertEqual(credit.meta["max_loss"], 375.0)
        close = schwab.build_vertical("SPY261218C00600000", "SPY261218C00605000", 3, 3, opening=False, now=NOW)
        self.assertEqual(close.payload["orderType"], "NET_CREDIT")
        self.assertEqual([l["instruction"] for l in close.payload["orderLegCollection"]], ["SELL_TO_CLOSE", "BUY_TO_CLOSE"])

    def test_vertical_validation(self):
        bad = [("SPY261218C00600000", "SPY261219C00605000"), ("SPY261218C00600000", "SPY261218P00605000"),
               ("SPY261218C00600000", "QQQ261218C00605000"), ("SPY261218C00600000", "SPY261218C00600000")]
        for long, short in bad:
            with self.assertRaises(ValueError):
                schwab.build_vertical(long, short, 1, 1, now=NOW)
        with self.assertRaises(ValueError):
            schwab.build_vertical("SPY261218C00600000", "SPY261218C00605000", 1, 1, order_type="NET_CREDIT", now=NOW)
        with self.assertRaises(ValueError):
            schwab.build_vertical("SPY261218C00600000", "SPY261218C00605000", 1, 5, now=NOW)  # >= width
        self.assertEqual(schwab.build_vertical("SPY261218C00600000", "SPY261218C00605000", 1, 1,
                                               order_type="LIMIT", now=NOW).payload["orderType"], "LIMIT")

    def test_quantity_and_price_validation(self):
        for qty in (0, -1, 1.5, True, 1001, "2"):
            with self.assertRaises(ValueError):
                schwab.build_single_option(CALL, "BUY_TO_OPEN", qty, 1, now=NOW)
        for price in (0, -1, "abc", float("nan")):
            with self.assertRaises(ValueError):
                schwab.build_single_option(CALL, "BUY_TO_OPEN", 1, price, now=NOW)
        with self.assertRaises(ValueError):
            schwab.build_single_option("SPY", "BUY_TO_OPEN", 1, 1, now=NOW)

    def test_zero_dte_metadata_and_cutoff(self):
        zero = "SPY261216C00600000"
        order = schwab.build_single_option(zero, "BUY_TO_OPEN", 1, 1, now=NOW)
        self.assertTrue(order.meta["zero_dte"])
        self.assertEqual(order.meta["flatten_by"], "2026-12-16T15:30:00-05:00")
        late = datetime(2026, 12, 16, 15, 31, tzinfo=EASTERN)
        with self.assertRaises(ValueError):
            schwab.build_single_option(zero, "BUY_TO_OPEN", 1, 1, now=late)
        schwab.build_single_option(zero, "SELL_TO_CLOSE", 1, 1, now=late)  # exits stay allowed
        with self.assertRaises(ValueError):
            schwab.build_single_option("SPY261215C00600000", "SELL_TO_CLOSE", 1, 1, now=NOW)  # expired


class ReadOnlyTests(SchwabCase):
    """Prompt 87: this module cannot send an order. Live orders belong to backend/live_execution.py."""

    def test_the_old_order_path_and_its_flags_are_gone(self):
        for name in ("place_order", "check_live", "live_orders_enabled", "LIVE_SUBMISSION_FENCED", "LiveOrderBlocked"):
            self.assertFalse(hasattr(schwab, name), name)
        self.assertNotIn("SCHWAB_LIVE_ORDERS", Path(schwab.__file__).read_text(encoding="utf-8"))
        with patch.dict(os.environ, {"SCHWAB_LIVE_ORDERS": "1"}):
            self.assertFalse(schwab.get_client().status()["live_orders_enabled"])

    def test_client_refuses_write_methods_and_bodies(self):
        handler = Handler({})
        client = self.logged_in(handler)
        for method, body in (("POST", {}), ("PUT", {}), ("DELETE", None), ("patch", None), ("GET", {}), ("get", None)):
            with self.assertRaises(schwab.SchwabError) as refused:
                asyncio.run(client.request(method, "/trader/v1/accounts/ABCDEF0123456789/orders", json_body=body))
            self.assertEqual(refused.exception.status, 403)
        self.assertEqual(handler.requests, [])

    def test_client_reads_listed_paths_only(self):
        handler = Handler({})
        client = self.logged_in(handler)
        base = "/trader/v1/accounts"
        for path in ("/", base, f"{base}/HASH/previewOrder", f"{base}/HASH/orders/1", f"{base}/../orders", f"{base}/%2e%2e/orders",
                     f"{base}/HASH/orders?x=1", "/trader/v1/orders", "/v1/oauth/token", "https://example.com/marketdata/v1/quotes",
                     f"{base}/HASH/orders\n"):
            with self.assertRaises(schwab.SchwabError) as refused:
                asyncio.run(client.request("GET", path))
            self.assertEqual(refused.exception.status, 403, path)
        self.assertEqual(handler.requests, [])
        for path in (f"{base}/accountNumbers", f"{base}/AB12%3D%3D", f"{base}/AB12/orders", schwab.USER_PREFERENCE_PATH,
                     schwab.QUOTES_PATH, schwab.CHAINS_PATH, schwab.EXPIRATIONS_PATH, schwab.PRICE_HISTORY_PATH,
                     schwab.MARKET_HOURS_PATH):
            self.assertTrue(schwab.READ_PATHS.fullmatch(path), path)

    def test_preview_has_no_network_and_warns(self):
        preview = schwab.preview(schwab.build_single_option("SPY261216C00600000", "BUY_TO_OPEN", 1, 1, now=NOW))
        self.assertEqual((preview["mode"], preview["live_orders_enabled"]), ("preview", False))
        self.assertTrue(any("0DTE" in w for w in preview["warnings"]))


class SecrecyTests(SchwabCase):
    def test_logs_never_contain_secrets(self):
        stream = io.StringIO()
        handler_log = logging.StreamHandler(stream)
        logger = logging.getLogger("bullward.schwab")
        logger.addHandler(handler_log)
        logger.setLevel(logging.DEBUG)
        try:
            ok = Handler({"/v1/oauth/token": httpx.Response(200, json=token_body("NEWACCESS-2", "NEWREFRESH-2"))})
            client = self.client(ok)
            asyncio.run(client.authorize(redirect(client.authorize_url())))
            client = self.logged_in(Handler({"/v1/oauth/token": httpx.Response(401, json={"error": "invalid_client"})}),
                                    access_left=0)
            with self.assertRaises(schwab.SchwabError) as ctx:
                asyncio.run(client.access_token())
            text = stream.getvalue() + str(ctx.exception) + json.dumps(client.status()) + repr(client)
        finally:
            logger.removeHandler(handler_log)
            logger.setLevel(logging.NOTSET)
        self.assertIn("Schwab", text)
        self.assertNoSecrets(text)
        self.assertEqual(client.redact(f"x {SECRET} {ACCESS}"), "x *** ***")


class RouteTests(SchwabCase):
    def setUp(self):
        super().setUp()
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from backend import option_routes
        app = FastAPI()
        app.include_router(option_routes.router)
        app.state.feed = type("Feed", (), {"db_path": Path(self.dir.name) / "db.sqlite3"})()
        self.http = TestClient(app)

    def test_status_route_contract(self):
        schwab.set_client(self.logged_in())
        body = self.http.get("/api/schwab/status").json()
        self.assertEqual(body["state"], "ok")
        self.assertNoSecrets(json.dumps(body))

    def test_options_schwab_unauthorized_is_503(self):
        schwab.set_client(self.client(Handler({})))
        response = self.http.get("/api/options", params={"symbol": "SPY", "source": "schwab"})
        self.assertEqual(response.status_code, 503)
        self.assertIn("login required", response.json()["detail"])

    def test_options_schwab_source_records_iv(self):
        from backend.observations import initialize_database
        initialize_database(Path(self.dir.name) / "db.sqlite3")
        handler = Handler({"/marketdata/v1/expirationchain": httpx.Response(200, json={"expirationList": [
                               {"expirationDate": "2026-12-18"}]}),
                           "/marketdata/v1/chains": httpx.Response(200, json=CHAIN)})
        schwab.set_client(self.logged_in(handler))
        with patch("backend.option_chain.today", return_value=datetime(2026, 12, 16).date()):
            response = self.http.get("/api/options", params={"symbol": "SPY", "source": "schwab", "count": 1})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["source"], "Schwab")
        self.assertEqual(body["contracts"][0]["history"], [0.185])

    def sign_in(self):
        """Schwab sign-in needs a session on a password-protected profile (Prompt 87 C-be)."""
        from backend import auth
        from backend.observations import initialize_database
        path = Path(self.dir.name) / "db.sqlite3"
        initialize_database(path)
        owner = auth.create_account(path, auth.SignUp(display_name="Owner", login="owner", password="Rudder!Lake7"))
        self.http.cookies.set(auth.COOKIE_NAME, auth.create_session(path, owner["id"])[0])

    def test_authorize_route(self):
        self.sign_in()
        schwab.set_client(self.client(Handler({"/v1/oauth/token": httpx.Response(200, json=token_body())})))
        with patch("backend.schwab_callback.start"):
            opened = self.http.get("/api/schwab/login", follow_redirects=False)
        response = self.http.post("/api/schwab/authorize", json={"redirect_url": redirect(opened.headers["location"])})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["state"], "ok")
        self.assertNoSecrets(response.text)
        bad = self.http.post("/api/schwab/authorize", json={"redirect_url": "https://127.0.0.1:8182/?nocode=1"})
        self.assertEqual(bad.status_code, 400)

    def test_login_redirect(self):
        self.sign_in()
        schwab.set_client(self.client())
        with patch("backend.schwab_callback.start"):        # no real listener, which would leave its certificate behind
            response = self.http.get("/api/schwab/login", follow_redirects=False)
        self.assertEqual(response.status_code, 307)
        self.assertTrue(response.headers["location"].startswith("https://api.schwabapi.com/v1/oauth/authorize?"))


if __name__ == "__main__":
    unittest.main()
