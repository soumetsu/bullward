"""Deterministic Webull fast-path tests. No test reaches the network."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from backend import live_feed, venues, webull
from backend.database import migrate_database
from backend.live_feed import LiveFeed


STAMP = 1_800_000_000_000


async def inline(function, *args, **kwargs):
    return function(*args, **kwargs)


def raw(symbol, price="101.25"):
    return {
        "symbol": symbol, "price": price, "last_trade_time": str(STAMP),
        "bid_price": "101.20", "ask_price": "101.30", "bid_size": "11",
        "ask_size": "13", "quote_time": str(STAMP + 2), "volume": "99",
    }


class WebullHttpTests(unittest.TestCase):
    def tearDown(self):
        webull.close_http_client()

    def test_batching_reuses_one_async_pool_and_preserves_l1(self):
        requests = []

        async def handler(request):
            symbols = request.url.params["symbols"].split(",")
            requests.append((id(webull._client), tuple(symbols)))
            return webull.httpx.Response(200, json=[raw(symbol) for symbol in symbols])

        webull.install_http_transport(webull.httpx.MockTransport(handler))
        with patch.dict(os.environ, {"WEBULL_API_KEY": "test-key", "WEBULL_API_SECRET": "test-secret"}):
            first = webull.snapshots(("AAPL", "MSFT", "NVDA"), batch_size=2, concurrency=2)
            second = webull.snapshot("SPY")

        self.assertEqual({batch for _, batch in requests[:2]}, {("AAPL", "MSFT"), ("NVDA",)})
        self.assertEqual(requests[2][1], ("SPY",))
        self.assertEqual(len({client for client, _ in requests}), 1)
        self.assertEqual(first["AAPL"]["bid"], 101.2)
        self.assertEqual(first["AAPL"]["ask"], 101.3)
        self.assertEqual(first["AAPL"]["bid_size"], 11)
        self.assertEqual(first["AAPL"]["ask_size"], 13)
        self.assertEqual(first["AAPL"]["last"], 101.25)
        self.assertEqual(first["AAPL"]["quote_time_ms"], STAMP + 2)
        self.assertGreater(first["AAPL"]["recv_ts_ms"], 0)
        self.assertEqual(second["id"], "SPY")

    def test_concurrent_first_calls_start_one_pool_loop(self):
        """Regression: simultaneous first requests used to start two pool threads sharing one client, so about
        half of all later requests failed with "bound to a different event loop"."""
        import threading
        from concurrent.futures import ThreadPoolExecutor

        webull.close_http_client()

        async def handler(request):
            await asyncio.sleep(0.01)
            symbols = request.url.params["symbols"].split(",")
            return webull.httpx.Response(200, json=[raw(symbol) for symbol in symbols])

        webull._http_pool._transport = webull.httpx.MockTransport(handler)
        with patch.dict(os.environ, {"WEBULL_API_KEY": "test-key", "WEBULL_API_SECRET": "test-secret"}):
            start = threading.Barrier(8)

            def call(_):
                start.wait()
                return webull.snapshot("SPY")["id"]

            with ThreadPoolExecutor(8) as pool:
                first = list(pool.map(call, range(8)))
            later = [webull.snapshot("SPY")["id"] for _ in range(4)]

        threads = [thread for thread in threading.enumerate() if thread.name == "webull-httpx"]
        self.assertEqual(len(threads), 1)
        self.assertEqual(first + later, ["SPY"] * 12)

    def test_http_errors_are_sanitized(self):
        async def handler(_request):
            return webull.httpx.Response(429, text="sensitive upstream detail")

        webull.install_http_transport(webull.httpx.MockTransport(handler))
        with patch.dict(os.environ, {"WEBULL_API_KEY": "test-key", "WEBULL_API_SECRET": "test-secret"}):
            with self.assertRaises(webull.WebullError) as caught:
                webull.snapshot("AAPL")
        self.assertEqual((caught.exception.status, caught.exception.http_status), ("limited", 429))
        self.assertNotIn("sensitive", str(caught.exception))

    def test_production_host_refuses_trading_and_account_paths(self):
        """Prompt 87 fence: only /market-data/* may reach api.webull.com; sandbox trading still works."""
        hosts = []

        async def handler(request):
            hosts.append((request.url.host, request.url.path))
            return webull.httpx.Response(200, json=[])

        webull.install_http_transport(webull.httpx.MockTransport(handler))
        env = {"WEBULL_API_KEY": "test-key", "WEBULL_API_SECRET": "test-secret",
               "WEBULL_PAPER_API_KEY": "paper-key", "WEBULL_PAPER_API_SECRET": "paper-secret"}
        blocked = [(path, body) for path in (
            "/trading/orders/place", "/trading/orders/cancel", "/trading/accounts/list",
            "/trading/assets/positions/list", "/openapi/account/list", "/market-data/../trading/orders/place",
            "/market-data/stocks/snapshots/list?x=/trading", "/market-data/stocks/%2e%2e/snapshots/list",
            "//market-data/stocks/snapshots/list", "/market-data//stocks/snapshots/list",
            "/market-data/stocks/snapshots/list/", "/MARKET-DATA/stocks/snapshots/list",
            "/market-data/streaming/subscribe", "trading/orders/place", "") for body in (None, b"{}")]
        blocked += [(webull.SNAPSHOTS, b"{}"), (webull.BARS, None)]   # allowed path, wrong method
        allowed = [(webull.SNAPSHOTS, None), (webull.BARS, b"{}"), ("/market-data/options/snapshots/list", None),
                   ("/market-data/crypto/snapshots/list", None)]
        with patch.dict(os.environ, env):
            for path, body in blocked:
                with self.subTest(path=path, method="GET" if body is None else "POST"):
                    with self.assertRaises(webull.WebullError) as caught:
                        webull._market_request(path, {}, body)
                    self.assertEqual(caught.exception.status, "production_path_blocked")
            self.assertEqual(hosts, [])
            for path, body in allowed:
                webull._market_request(path, {}, body)
            webull._market_request("/trading/accounts/list", {}, paper=True)
        self.assertEqual(hosts, [(webull.HOST, path) for path, _ in allowed]
                         + [(webull.PAPER_HOST, "/trading/accounts/list")])

    def test_concurrent_single_symbol_feeds_are_coalesced(self):
        requests = []

        async def handler(request):
            symbols = request.url.params["symbols"].split(",")
            requests.append(tuple(symbols))
            return webull.httpx.Response(200, json=[raw(symbol) for symbol in symbols])

        async def fetch():
            return await asyncio.gather(webull.snapshot_async("AAPL"), webull.snapshot_async("MSFT"),
                                        webull.snapshot_async("AAPL"))

        webull.install_http_transport(webull.httpx.MockTransport(handler))
        with patch.dict(os.environ, {"WEBULL_API_KEY": "test-key", "WEBULL_API_SECRET": "test-secret"}):
            quotes = asyncio.run(fetch())
        self.assertEqual(requests, [("AAPL", "MSFT")])
        self.assertEqual([quote["id"] for quote in quotes], ["AAPL", "MSFT", "AAPL"])


class FakeClock:
    def __init__(self):
        self.value = 0.0
        self.sleeps = []

    def __call__(self):
        return self.value

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.value += seconds


class FakeStream:
    def __init__(self, clock, *, connection_failures=0, stale=False):
        self.clock = clock
        self.connection_failures = connection_failures
        self.stale = stale
        self.connects = 0
        self.disconnects = 0
        self.subscriptions = []

    async def connect(self):
        self.connects += 1
        if self.connects <= self.connection_failures:
            raise ConnectionError("controlled")

    async def disconnect(self):
        self.disconnects += 1

    async def subscribe(self, symbols):
        self.subscriptions.append(("subscribe", symbols))

    async def unsubscribe(self, symbols):
        self.subscriptions.append(("unsubscribe", symbols))

    async def receive(self, timeout):
        if self.stale:
            self.clock.value += timeout
            raise TimeoutError
        return raw("AAPL")


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_subscribe_and_unsubscribe_are_per_symbol(self):
        clock = FakeClock()
        transport = FakeStream(clock)
        adapter = webull.WebullStreamAdapter(transport, heartbeat_seconds=1, stale_after=2)
        adapter.connected = True
        await adapter.subscribe("AAPL")
        await adapter.subscribe("MSFT")
        await adapter.subscribe("AAPL")
        await adapter.unsubscribe("AAPL")
        self.assertEqual(transport.subscriptions, [
            ("subscribe", ("AAPL",)), ("subscribe", ("MSFT",)), ("unsubscribe", ("AAPL",)),
        ])

    async def test_reconnects_with_bounded_exponential_backoff_and_resubscribes(self):
        clock = FakeClock()
        transport = FakeStream(clock, connection_failures=2)

        async def no_fallback(_symbols):
            return {}

        adapter = webull.WebullStreamAdapter(transport, heartbeat_seconds=1, stale_after=2,
                                             max_backoff=8, clock=clock, sleep=clock.sleep,
                                             fallback=no_fallback)
        await adapter.subscribe("AAPL")

        async def stop_on_quote(quote):
            self.assertEqual(quote["id"], "AAPL")
            raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await adapter.run(stop_on_quote)
        self.assertEqual(transport.connects, 3)
        self.assertEqual(clock.sleeps, [1.0, 2.0])
        self.assertEqual(transport.subscriptions, [("subscribe", ("AAPL",))])

    async def test_stale_stream_automatically_falls_back_to_batched_polling(self):
        clock = FakeClock()
        transport = FakeStream(clock, stale=True)
        fallback_calls = []

        async def fallback(symbols):
            fallback_calls.append(symbols)
            return {"AAPL": webull.normalize_snapshot([raw("AAPL")], "AAPL", STAMP + 9)}

        adapter = webull.WebullStreamAdapter(transport, heartbeat_seconds=1, stale_after=2,
                                             clock=clock, sleep=clock.sleep, fallback=fallback)
        await adapter.subscribe("AAPL")

        async def stop_on_fallback(quote):
            self.assertEqual(quote["recv_ts_ms"], STAMP + 9)
            self.assertEqual(adapter.mode, "polling")
            raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await adapter.run(stop_on_fallback)
        self.assertEqual(fallback_calls, [("AAPL",)])
        self.assertEqual(transport.disconnects, 1)


class StorageAndVenueTests(unittest.TestCase):
    def make_database(self, directory):
        path = Path(directory) / "webull-fast.sqlite3"
        migrate_database(path)
        return path

    def test_live_feed_stores_all_l1_fields_and_receipt_time(self):
        temp_root = Path.cwd() / ".bullward-local" / "tmp"
        temp_root.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=temp_root) as directory:
            path = self.make_database(directory)
            message = webull.normalize_snapshot([raw("AAPL")], "AAPL", STAMP + 9)
            with patch.object(live_feed.asyncio, "to_thread", inline):
                asyncio.run(LiveFeed(path)._record_quote(message))
            with closing(sqlite3.connect(path)) as db:
                source_json, received = db.execute(
                    "SELECT source_message_json,received_at_utc FROM observations"
                ).fetchone()
            stored = json.loads(source_json)
            self.assertEqual(
                {key: stored[key] for key in ("bid", "ask", "bid_size", "ask_size", "last",
                                               "quote_time_ms", "recv_ts_ms")},
                {"bid": 101.2, "ask": 101.3, "bid_size": 11, "ask_size": 13,
                 "last": 101.25, "quote_time_ms": STAMP + 2, "recv_ts_ms": STAMP + 9},
            )
            self.assertEqual(datetime.fromisoformat(received), datetime.fromtimestamp((STAMP + 9) / 1000, UTC))

    def test_per_symbol_fences_allow_others_and_release_terminal_orders(self):
        self.assertIs(venues.symbol_order_lock("book", "AAPL", False),
                      venues.symbol_order_lock("book", "AAPL", False))
        self.assertIsNot(venues.symbol_order_lock("book", "AAPL", False),
                         venues.symbol_order_lock("book", "MSFT", False))
        data = {"open_order_keys": [["EQUITY", "AAPL"], ["OPTION", "AAPL261218C00100000"]]}
        self.assertTrue(venues.remote_order_open(data, "AAPL", False))
        self.assertFalse(venues.remote_order_open(data, "MSFT", False))
        self.assertTrue(venues.remote_order_open(data, "AAPL261218C00100000", True))

        temp_root = Path.cwd() / ".bullward-local" / "tmp"
        temp_root.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=temp_root) as directory:
            path = self.make_database(directory)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",
                           ("aapl", "book", "AAPL", "BUY", 1, "100", "submitted", "now", None))
                db.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",
                           ("msft", "book", "MSFT", "BUY", 1, "100", "filled", "now", None))
                self.assertTrue(venues.unresolved_ticket(db, "book", "AAPL"))
                self.assertFalse(venues.unresolved_ticket(db, "book", "MSFT"))
                for status in ("filled", "cancelled"):
                    db.execute("UPDATE tickets SET status=? WHERE id='aapl'", (status,))
                    self.assertFalse(venues.unresolved_ticket(db, "book", "AAPL"))

    def test_bracket_payloads_match_webull_combo_contract(self):
        oco = venues.oco_payload("AAPL", "SELL", 2, Decimal("120.50"), Decimal("95.25"), "combo")
        self.assertEqual(oco, {
            "client_combo_order_id": "combo",
            "new_orders": [
                {"client_order_id":"combo-tp","combo_type":"OCO","order_type":"LIMIT",
                 "limit_price":"120.50","quantity":"2","side":"SELL","time_in_force":"DAY",
                 "entrust_type":"QTY","instrument_type":"EQUITY","market":"US","symbol":"AAPL",
                 "support_trading_session":"CORE"},
                {"client_order_id":"combo-sl","combo_type":"OCO","order_type":"STOP_LOSS",
                 "stop_price":"95.25","quantity":"2","side":"SELL","time_in_force":"DAY",
                 "entrust_type":"QTY","instrument_type":"EQUITY","market":"US","symbol":"AAPL",
                 "support_trading_session":"CORE"},
            ],
        })
        otoco = venues.otoco_payload("AAPL", "BUY", 2, Decimal("100"), Decimal("120.50"),
                                     Decimal("95.25"), "combo")
        self.assertEqual([order["combo_type"] for order in otoco["new_orders"]],
                         ["MASTER", "OTOCO", "OTOCO"])
        self.assertEqual([order["client_order_id"] for order in otoco["new_orders"]],
                         ["combo-en", "combo-tp", "combo-sl"])
        with self.assertRaisesRegex(ValueError, "equities only"):
            venues.bracket_payload("AAPL261218C00100000", True, "BUY", 1, Decimal("1"), "x",
                                   {"kind":"OTOCO", "take_profit":"2", "stop_loss":".5"})

    def test_submit_bracket_is_explicit_and_sandbox_previewed_before_place(self):
        temp_root = Path.cwd() / ".bullward-local" / "tmp"
        temp_root.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=temp_root) as directory:
            path = self.make_database(directory)
            account_id = "test-paper-account"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("INSERT INTO sandbox_book VALUES (?,?,?)",
                           ("live", sha256(account_id.encode()).hexdigest(), "{}"))
            state = {"cash":"10000", "buying_power":"10000", "option_power":"10000",
                     "position_details":[], "open_order_keys":[]}
            calls = []

            def sandbox(endpoint, _params, body=None):
                calls.append((endpoint, json.loads(body)))
                return {"estimated_cost":"100"} if endpoint == "orders/preview" else {"accepted":True}

            bracket = {"kind":"OTOCO", "take_profit":"120.50", "stop_loss":"95.25"}
            with patch.object(venues, "refresh", return_value=(account_id,state)), \
                    patch.object(venues, "sandbox", side_effect=sandbox):
                status, _ = venues.submit(path,"live","AAPL",False,"BUY",2,Decimal("100"),
                                           "combo",bracket=bracket)
            self.assertEqual(status, "submitted")
            self.assertEqual([name for name, _ in calls], ["orders/preview", "orders/place"])
            self.assertEqual(calls[0][1], calls[1][1])
            self.assertEqual(calls[0][1]["account_id"], account_id)
            self.assertEqual([order["combo_type"] for order in calls[0][1]["new_orders"]],
                             ["MASTER", "OTOCO", "OTOCO"])
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT code,status FROM tickets WHERE id='combo'").fetchone(),
                                 ("AAPL", "submitted"))


if __name__ == "__main__":
    unittest.main()
