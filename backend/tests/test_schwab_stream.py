"""Schwab Streamer client: login, subscriptions, field maps, delta merge, rotation, staleness, degrade.

No network: a fake WebSocket, a fake monotonic clock and httpx MockTransport for userPreference.
"""
import asyncio
import io
import json
import logging

from backend import schwab, schwab_stream as ss
from backend.schwab import httpx
from backend.tests.test_schwab import ACCESS, Handler, SchwabCase, token_body
from backend.webull import StreamUnavailable, WebullStreamAdapter, normalize_stream_message

T_MS = 1_800_000_000_000
INFO = {"streamerSocketUrl": "wss://streamer.example.invalid/ws", "schwabClientCustomerId": "CUSTOMER-ID-123456",
        "schwabClientCorrelId": "CORREL-ID-abcdef", "schwabClientChannel": "N9", "schwabClientFunctionId": "APIAPP"}
OPTION = "SPY261218C00600000"
OPTION_KEY = "SPY   261218C00600000"


class Mono:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeSocket:
    def __init__(self, login_code=0, answer_login=True):
        self.sent, self.inbox, self.closed = [], asyncio.Queue(), False
        self.login_code, self.answer_login = login_code, answer_login

    async def send(self, message):
        for request in json.loads(message)["requests"]:
            self.sent.append(request)
            if request["command"] == "LOGIN" and self.answer_login:
                self.push({"response": [{"service": "ADMIN", "command": "LOGIN", "requestid": request["requestid"],
                                         "content": {"code": self.login_code, "msg": "x"}}]})

    async def recv(self):
        if self.closed:
            raise ConnectionError("closed")
        return await self.inbox.get()

    async def close(self):
        self.closed = True

    def push(self, frame):
        self.inbox.put_nowait(json.dumps(frame))

    def commands(self, service=None):
        return [r for r in self.sent if service is None or r["service"] == service]


class Connector:
    def __init__(self, *sockets, fail=0):
        self.sockets, self.urls, self.fail, self.made = list(sockets), [], fail, []

    async def __call__(self, url):
        self.urls.append(url)
        if self.fail:
            self.fail -= 1
            raise OSError("refused")
        sock = self.sockets.pop(0) if self.sockets else FakeSocket()
        self.made.append(sock)
        return sock


def data(service, *items):
    return {"data": [{"service": service, "timestamp": T_MS, "command": "SUBS", "content": list(items)}]}


def equity(key="AAPL", **fields):
    return {"key": key, "delayed": False, "assetMainType": "EQUITY", **{str(k): v for k, v in fields.items()}}


FULL_AAPL = {1: 199.5, 2: 199.6, 3: 199.55, 4: 300, 5: 400, 8: 12345678, 33: 199.55, 34: T_MS + 5, 35: T_MS}


def eq(numbered, key="AAPL"):
    return {**equity(key), **{str(k): v for k, v in numbered.items()}}


class StreamCase(SchwabCase):
    def setUp(self):
        super().setUp()
        self.mono = Mono()
        self.routes = {"/trader/v1/userPreference": httpx.Response(200, json={"accounts": [], "streamerInfo": [INFO]}),
                       "/v1/oauth/token": httpx.Response(200, json=token_body("NEWACCESS-0000000000", "NEWREFRESH-000000000"))}
        self.handler = Handler(self.routes)
        self.logs = io.StringIO()
        self.log_handler = logging.StreamHandler(self.logs)
        for name in ("bullward.schwab_stream", "bullward.schwab"):
            logging.getLogger(name).addHandler(self.log_handler)
            logging.getLogger(name).setLevel(logging.DEBUG)

    def tearDown(self):
        for name in ("bullward.schwab_stream", "bullward.schwab"):
            logging.getLogger(name).removeHandler(self.log_handler)
        self.assertNoSecrets(self.logs.getvalue())
        super().tearDown()

    def transport(self, connector, client=None, **kw):
        client = client or self.logged_in(self.handler)
        return ss.SchwabStreamTransport(client, connector=connector, clock=self.mono, wall_ms=lambda: T_MS + 50,
                                        stale_after=30.0, login_timeout=1.0, **kw)

    def run_async(self, coro):
        return asyncio.run(asyncio.wait_for(coro, 5))


class LoginAndSubscribeTests(StreamCase):
    def test_login_uses_streamer_info_and_access_token(self):
        sock, connector = FakeSocket(), None
        connector = Connector(sock)
        t = self.transport(connector)
        self.run_async(t.connect())
        self.assertEqual(connector.urls, [INFO["streamerSocketUrl"]])
        login = sock.sent[0]
        self.assertEqual((login["service"], login["command"]), ("ADMIN", "LOGIN"))
        self.assertEqual(login["parameters"], {"Authorization": ACCESS, "SchwabClientChannel": "N9",
                                               "SchwabClientFunctionId": "APIAPP"})
        self.assertEqual(login["SchwabClientCustomerId"], INFO["schwabClientCustomerId"])
        self.assertEqual(login["SchwabClientCorrelId"], INFO["schwabClientCorrelId"])
        self.assertEqual(t.state, "streaming")
        self.assertEqual(self.handler.requests[0].headers["Authorization"], f"Bearer {ACCESS}")
        status = json.dumps(t.status())
        self.assertNoSecrets(status)
        self.assertNotIn("CUSTOMER", status)
        self.assertNotIn("wss://", status)
        # 30-minute session: rotation is scheduled before the access token expires (1500 s left - margin).
        self.assertAlmostEqual(t.session_deadline - self.mono.now, 1500 - ss.SESSION_MARGIN)

    def test_subs_then_add_then_unsubs_with_numeric_fields(self):
        sock = FakeSocket()
        t = self.transport(Connector(sock))

        async def go():
            await t.subscribe(("aapl", "MSFT"))
            await t.connect()
            await t.subscribe(("AAPL", "NVDA", OPTION))
            await t.subscribe(("NVDA",))  # duplicate: no request
            await t.unsubscribe(("MSFT",))
        self.run_async(go())
        eqs = sock.commands(ss.EQUITIES)
        self.assertEqual([r["command"] for r in eqs], ["SUBS", "ADD", "UNSUBS"])
        self.assertEqual(eqs[0]["parameters"]["keys"], "AAPL,MSFT")
        self.assertEqual(eqs[0]["parameters"]["fields"].split(",")[:6], ["0", "1", "2", "3", "4", "5"])
        self.assertEqual(eqs[1]["parameters"]["keys"], "NVDA")
        self.assertEqual(eqs[2]["parameters"], {"keys": "MSFT"})
        opt = sock.commands(ss.OPTIONS)
        self.assertEqual(len(opt), 1)
        self.assertEqual((opt[0]["command"], opt[0]["parameters"]["keys"]), ("SUBS", OPTION_KEY))
        for field in (2, 3, 4, 16, 17, 28, 29, 30, 31, 10, 9, 38, 39):
            self.assertIn(str(field), opt[0]["parameters"]["fields"].split(","))
        ids = [r["requestid"] for r in sock.sent]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(t.wanted[ss.EQUITIES], {"AAPL", "NVDA"})


class FieldMappingTests(StreamCase):
    def test_documented_field_numbers(self):
        e, o = ss.EQUITY_FIELDS, ss.OPTION_FIELDS
        self.assertEqual((e["bid"], e["ask"], e["last"], e["bid_size"], e["ask_size"], e["volume"],
                          e["mark"], e["quote_time_ms"], e["trade_time_ms"]), (1, 2, 3, 4, 5, 8, 33, 34, 35))
        self.assertEqual((o["bid"], o["ask"], o["last"], o["volume"], o["open_interest"], o["volatility"],
                          o["bid_size"], o["ask_size"], o["delta"], o["gamma"], o["theta"], o["vega"], o["rho"],
                          o["mark"], o["quote_time_ms"], o["trade_time_ms"]),
                         (2, 3, 4, 8, 9, 10, 16, 17, 28, 29, 30, 31, 32, 37, 38, 39))

    def test_equity_mapping_and_delta_merge(self):
        sock = FakeSocket()
        t = self.transport(Connector(sock))

        async def go():
            await t.subscribe("AAPL")
            await t.connect()
            sock.push(data(ss.EQUITIES, eq(FULL_AAPL)))
            first = await t.receive(1)
            sock.push({"notify": [{"heartbeat": str(T_MS + 900)}]})
            sock.push(data(ss.EQUITIES, eq({1: 199.52, 34: T_MS + 1000})))  # bid + quote time only
            second = await t.receive(1)
            return first, second
        first, second = self.run_async(go())
        self.assertEqual({k: first[k] for k in schwab.L1_KEYS},
                         {"symbol": "AAPL", "bid": 199.5, "ask": 199.6, "bid_size": 300, "ask_size": 400,
                          "last": 199.55, "quote_time_ms": T_MS + 5, "recv_ts_ms": T_MS + 50})
        self.assertEqual((first["volume"], first["trade_time_ms"], first["delayed"]), (12345678, T_MS, False))
        self.assertEqual((second["bid"], second["ask"], second["last"], second["ask_size"], second["quote_time_ms"]),
                         (199.52, 199.6, 199.55, 400, T_MS + 1000))
        self.assertEqual(t.last_heartbeat_ms, T_MS + 900)
        # Compatible with the Webull adapter normalizer.
        norm = normalize_stream_message(second, T_MS + 50)
        self.assertEqual((norm["bid"], norm["ask"], norm["bid_size"], norm["last"], norm["quote_time_ms"]),
                         (199.52, 199.6, 300, 199.55, T_MS + 1000))

    def test_option_mapping_greeks_and_incomplete_suppression(self):
        sock = FakeSocket()
        t = self.transport(Connector(sock))

        async def go():
            await t.subscribe(OPTION)
            await t.connect()
            # No bid yet (0) -> not emitted to the adapter path, but kept in state.
            sock.push(data(ss.OPTIONS, {"key": OPTION_KEY, "2": 0, "3": 4.2, "4": 4.1, "39": T_MS}))
            with self.assertRaises(TimeoutError):
                await t.receive(0.05)
            sock.push(data(ss.OPTIONS, {"key": OPTION_KEY, "2": 4.0, "16": 12, "17": 9, "8": 321, "9": 4567,
                                        "10": 23.5, "28": 0.52, "29": 0.03, "30": -0.11, "31": 0.2, "32": 0.05,
                                        "35": 601.2, "22": "SPY", "38": T_MS + 7, "37": "NaN"}))
            return await t.receive(1)
        q = self.run_async(go())
        self.assertEqual(q["symbol"], OPTION)
        self.assertEqual((q["bid"], q["ask"], q["last"], q["bid_size"], q["ask_size"]), (4.0, 4.2, 4.1, 12, 9))
        self.assertEqual((q["delta"], q["gamma"], q["theta"], q["vega"], q["rho"]), (0.52, 0.03, -0.11, 0.2, 0.05))
        self.assertEqual((q["imp_vol"], q["open_interest"], q["volume"], q["underlying_price"]), (0.235, 4567, 321, 601.2))
        self.assertIsNone(q["mark"])  # NaN sentinel dropped
        self.assertEqual((q["quote_time_ms"], q["asset_type"], q["kind"]), (T_MS + 7, "OPTION", "option_stream"))
        self.assertEqual(t.snapshot(OPTION)["bid"], 4.0)

    def test_coalesces_backlog_and_ignores_unsubscribed(self):
        sock = FakeSocket()
        t = self.transport(Connector(sock))

        async def go():
            await t.subscribe("AAPL")
            await t.connect()
            sock.push({"data": [{"service": ss.EQUITIES, "content": [eq(FULL_AAPL), eq({3: 199.7}),
                                                                      eq({3: 1.0, 35: T_MS}, "TSLA")]}]})
            q = await t.receive(1)
            with self.assertRaises(TimeoutError):
                await t.receive(0.05)
            return q
        q = self.run_async(go())
        self.assertEqual(q["last"], 199.7)
        self.assertNotIn("TSLA", t.quotes)


class SessionTests(StreamCase):
    def test_staleness_raises(self):
        sock = FakeSocket()
        t = self.transport(Connector(sock))

        async def go():
            await t.connect()
            sock.push({"notify": [{"heartbeat": str(T_MS)}]})
            with self.assertRaises(TimeoutError):
                await t.receive(0.05)  # heartbeat consumed; no quote
            self.mono.now += 31
            await t.receive(0.05)
        with self.assertRaises(StreamUnavailable):
            self.run_async(go())
        self.assertEqual(t.state, "stale")

    def test_rotates_login_before_token_expiry_and_resubscribes(self):
        first, second = FakeSocket(), FakeSocket()
        client = self.logged_in(self.handler, access_left=1500)
        t = self.transport(Connector(first, second), client=client)

        async def go():
            await t.subscribe(("AAPL", OPTION))
            await t.connect()
            self.mono.now += 1500
            self.clock.now += 1500  # access token now expired: rotation must refresh it
            second.push(data(ss.EQUITIES, eq(FULL_AAPL)))
            return await t.receive(1)
        q = self.run_async(go())
        self.assertEqual(q["symbol"], "AAPL")
        self.assertTrue(first.closed)
        self.assertEqual(t.logins, 2)
        self.assertEqual(second.sent[0]["parameters"]["Authorization"], "NEWACCESS-0000000000")
        self.assertEqual({(r["service"], r["command"]) for r in second.sent[1:]},
                         {(ss.EQUITIES, "SUBS"), (ss.OPTIONS, "SUBS")})
        self.assertEqual([r.url.path for r in self.handler.requests],
                         ["/trader/v1/userPreference", "/v1/oauth/token"])  # streamer info cached

    def test_server_close_code_and_socket_close_raise(self):
        sock = FakeSocket()
        t = self.transport(Connector(sock))

        async def go():
            await t.connect()
            sock.push({"response": [{"service": "ADMIN", "requestid": "99", "content": {"code": 12, "msg": "max"}}]})
            await t.receive(1)
        with self.assertRaises(StreamUnavailable):
            self.run_async(go())

        sock2 = FakeSocket()
        t2 = self.transport(Connector(sock2))

        async def go2():
            await t2.connect()
            sock2.closed = True
            await t2.receive(1)
        with self.assertRaises(StreamUnavailable):
            self.run_async(go2())

    def test_failed_subscription_is_reported_not_fatal(self):
        sock = FakeSocket()
        t = self.transport(Connector(sock))

        async def go():
            await t.subscribe("AAPL")
            await t.connect()
            sub_id = sock.commands(ss.EQUITIES)[0]["requestid"]
            sock.push({"response": [{"service": ss.EQUITIES, "command": "SUBS", "requestid": sub_id,
                                     "content": {"code": 22, "msg": "bad"}}]})
            sock.push(data(ss.EQUITIES, eq(FULL_AAPL)))
            return await t.receive(1)
        self.assertEqual(self.run_async(go())["symbol"], "AAPL")
        self.assertIn("code 22", t.last_error)

    def test_login_denied_invalidates_access_token(self):
        client = self.logged_in(self.handler)
        t = self.transport(Connector(FakeSocket(login_code=3)), client=client)
        with self.assertRaises(StreamUnavailable):
            self.run_async(t.connect())
        self.assertIsNone(client.access_expires_at())  # forced refresh on next use
        self.assertIsNone(t.ws)

    def test_login_timeout(self):
        t = self.transport(Connector(FakeSocket(answer_login=False)))
        t.login_timeout = 0.05
        with self.assertRaises(StreamUnavailable):
            self.run_async(t.connect())
        self.assertEqual(t.state, "error")


class UnauthorizedTests(StreamCase):
    def test_needs_login_degrades_without_network(self):
        connector = Connector()
        client = self.client(self.handler)  # no token file
        t = self.transport(connector, client=client)
        with self.assertRaises(ss.LoginRequired):
            self.run_async(t.connect())
        self.assertEqual((connector.urls, self.handler.requests), ([], []))
        status = t.status()
        self.assertEqual((status["state"], status["login_required"]), ("login_required", True))
        self.assertIn("login required", status["error"])
        self.assertEqual(self.run_async(ss.rest_quotes(["AAPL"], client=client)), {})

    def test_unconfigured_degrades(self):
        self.env.stop()
        from unittest.mock import patch
        import os
        with patch.dict(os.environ, {"SCHWAB_CLIENT_ID": "", "SCHWAB_CLIENT_SECRET": ""}):
            t = self.transport(Connector(), client=self.client(self.handler))
            with self.assertRaises(ss.LoginRequired):
                self.run_async(t.connect())
        self.env.start()
        self.assertEqual(t.state, "login_required")

    def test_missing_websockets_package_is_clean(self):
        from unittest.mock import patch
        import builtins
        real = builtins.__import__

        def fake(name, *a, **k):
            if name == "websockets":
                raise ImportError(name)
            return real(name, *a, **k)
        with patch("builtins.__import__", fake):
            with self.assertRaises(StreamUnavailable):
                self.run_async(ss.websockets_connect("wss://x.invalid/ws"))


class IntegrationTests(StreamCase):
    def test_webull_adapter_drives_transport(self):
        sock = FakeSocket()
        t = self.transport(Connector(sock))
        adapter = WebullStreamAdapter(t, heartbeat_seconds=0.5, stale_after=5.0, fallback=ss.rest_quotes)
        got = []

        async def go():
            await adapter.subscribe("AAPL")

            async def on_quote(q):
                got.append(q)
                raise asyncio.CancelledError
            task = asyncio.create_task(adapter.run(on_quote))
            while not sock.commands(ss.EQUITIES):
                await asyncio.sleep(0.01)
            sock.push(data(ss.EQUITIES, eq(FULL_AAPL)))
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.run_async(go())
        self.assertEqual(len(sock.commands(ss.EQUITIES)), 1)  # resubscribe on connect, no duplicate ADD
        q = got[0]
        self.assertEqual((q["id"], q["bid"], q["ask"], q["bid_size"], q["ask_size"], q["last"], q["quote_time_ms"]),
                         ("AAPL", 199.5, 199.6, 300, 400, 199.55, T_MS + 5))
        self.assertTrue(sock.closed)

    def test_runner_backoff_and_login_wait(self):
        sleeps = []

        async def sleep(seconds):
            sleeps.append(seconds)

        sock = FakeSocket()
        connector = Connector(sock, fail=2)
        t = self.transport(connector)
        runner = ss.SchwabStreamRunner(t, receive_timeout=0.05, sleep=sleep, login_retry=60)
        stop = asyncio.Event()
        got = []

        async def on_quote(q):
            got.append(q)
            stop.set()

        async def go():
            await t.subscribe(OPTION)
            task = asyncio.create_task(runner.run(on_quote, stop=stop))
            while not sock.commands(ss.OPTIONS):
                await asyncio.sleep(0.01)
            sock.push(data(ss.OPTIONS, {"key": OPTION_KEY, "2": 4.0, "3": 4.2, "4": 4.1, "39": T_MS, "38": T_MS}))
            await task
        self.run_async(go())
        self.assertEqual(sleeps, [1.0, 2.0])
        self.assertEqual((runner.reconnects, got[0]["symbol"]), (2, OPTION))

        sleeps.clear()
        stop2 = asyncio.Event()
        self.path.unlink()  # browser login never happened
        unauth = self.transport(Connector(), client=self.client(self.handler))

        async def sleep_then_stop(seconds):
            sleeps.append(seconds)
            stop2.set()
        runner2 = ss.SchwabStreamRunner(unauth, sleep=sleep_then_stop, login_retry=60)
        self.run_async(runner2.run(on_quote, stop=stop2))
        self.assertEqual(sleeps, [60])
        self.assertEqual(unauth.state, "login_required")


if __name__ == "__main__":
    import unittest
    unittest.main()
