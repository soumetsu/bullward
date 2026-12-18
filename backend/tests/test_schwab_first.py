"""Schwab-first market data: source resolver, Schwab chains/quotes with Webull fallback, live feed provider labels
and gating, receipt-time stamping, size units, and the preview-only Schwab order route. No network."""
import asyncio
import json
import os
import re
import sqlite3
import threading
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from backend import data_source, live_feed, option_chain, risk, schwab, schwab_stream, webull
from backend.database import migrate_database
from backend.schwab import httpx
from backend.tests.test_schwab import CHAIN, Handler, SchwabCase

NOW_MS = 1_800_000_000_600
QUOTE_T = 1_800_000_000_500


class FakeClock:
    def __init__(self, now=100.0):
        self.now = now

    def __call__(self):
        return self.now


class FakeClient:
    def __init__(self, state="ok"):
        self._state = state

    def state(self):
        return self._state


def resolver_for(state="ok", clock=None):
    client = FakeClient(state)
    return data_source.Resolver(clock=clock or FakeClock(), client_factory=lambda: client), client


class ResolverTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"INVEST_DATA_SOURCE": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_states_map_to_source_and_reason(self):
        for state, source, reason in (("ok", "schwab", None), ("expiring", "schwab", None),
                                      ("unconfigured", "webull", "unconfigured"),
                                      ("needs_login", "webull", "unauthorized"), ("expired", "webull", "expired")):
            with self.subTest(state=state):
                resolver, _ = resolver_for(state)
                choice = resolver.choose()
                self.assertEqual((choice.source, choice.reason, choice.requested, choice.strict),
                                 (source, reason, "auto", False))
                self.assertEqual(resolver.schwab_usable(), source == "schwab")

    def test_cooldown_after_failures_then_recovers(self):
        clock = FakeClock()
        resolver, _ = resolver_for("ok", clock)
        self.assertEqual(resolver.note_failure(schwab.SchwabError("Schwab rate limit reached", 429)), "rate_limited")
        self.assertEqual(resolver.choose().reason, "rate_limited")
        self.assertEqual(resolver.status()["cooldown"]["reason"], "rate_limited")
        clock.now += data_source.COOLDOWN_SECONDS["rate_limited"]
        self.assertEqual(resolver.choose().source, "schwab")
        resolver.note_failure("stale")
        self.assertEqual(resolver.choose().reason, "stale")
        resolver.note_success()
        self.assertIsNone(resolver.choose().reason)

    def test_rejected_and_no_loop_do_not_cool_down(self):
        resolver, _ = resolver_for("ok")
        self.assertEqual(resolver.note_failure(schwab.SchwabError("no chain", 404)), "rejected")
        self.assertEqual(resolver.note_failure(data_source.BridgeUnavailable("no_loop")), "no_loop")
        self.assertEqual(resolver.choose().source, "schwab")

    def test_classify(self):
        cases = [(schwab.SchwabError("x", 429), "rate_limited"),
                 (schwab.SchwabError("Schwab refresh token expired. Log in again (weekly).", 401), "expired"),
                 (schwab.SchwabError("Schwab login required.", 401), "unauthorized"),
                 (schwab.SchwabError("boom", 502), "unavailable"), (schwab.SchwabError("bad", 400), "rejected"),
                 (webull.StreamUnavailable("Schwab stream heartbeat is stale."), "stale"), (OSError("x"), "unavailable")]
        for error, reason in cases:
            self.assertEqual(data_source.classify(error), reason, repr(error))

    def test_overrides_and_setting(self):
        resolver, _ = resolver_for("needs_login")
        strict = resolver.choose("schwab")
        self.assertEqual((strict.source, strict.strict, strict.reason), ("schwab", True, None))
        self.assertEqual(resolver.choose("webull").as_dict()["reason"], "override")
        with patch.dict(os.environ, {"INVEST_DATA_SOURCE": "webull"}):
            ok, _ = resolver_for("ok")
            self.assertEqual((ok.choose().source, ok.choose().reason), ("webull", "override"))
            self.assertFalse(ok.schwab_usable())
            self.assertEqual(ok.status()["mode"], "webull")
        with patch.dict(os.environ, {"INVEST_DATA_SOURCE": "bogus"}):
            self.assertEqual(data_source.configured_mode(), "auto")
        with self.assertRaises(ValueError):
            resolver.choose("yahoo")

    def test_status_has_no_secrets_and_labels(self):
        resolver, _ = resolver_for("ok")
        status = resolver.status()
        self.assertEqual((status["source"], status["label"], status["schwab_state"]), ("schwab", "Schwab", "ok"))
        self.assertEqual(set(status), {"mode", "source", "label", "reason", "schwab_state", "cooldown"})

    def test_quote_age(self):
        rows = [{"quote_time_ms": NOW_MS - 100}, {"time": NOW_MS - 300}, {"quote_time_ms": None}, "junk"]
        self.assertEqual(data_source.quote_age_ms(rows, NOW_MS), 200)
        self.assertIsNone(data_source.quote_age_ms([], NOW_MS))

    def test_bridge_requires_a_bound_running_loop(self):
        resolver, _ = resolver_for("ok")

        async def value():
            return 7

        with self.assertRaises(data_source.BridgeUnavailable):
            resolver.run_sync(value)
        with LoopThread() as loop:
            resolver.bind_loop(loop)
            self.assertEqual(resolver.run_sync(value), 7)

            async def on_loop():
                return resolver.run_sync(value)

            with self.assertRaises(data_source.BridgeUnavailable):  # never block the loop it would run on
                asyncio.run_coroutine_threadsafe(on_loop(), loop).result(5)
        resolver.bind_loop(None)


class LoopThread:
    """A real event loop on a helper thread (the app loop stand-in); always stopped and joined."""

    def __enter__(self):
        self.loop = asyncio.new_event_loop()
        started = threading.Event()

        def serve():
            asyncio.set_event_loop(self.loop)
            self.loop.call_soon(started.set)
            self.loop.run_forever()

        self.thread = threading.Thread(target=serve, daemon=True)
        self.thread.start()
        started.wait(5)
        return self.loop

    def __exit__(self, *exc):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()


SCHWAB_OPTION_QUOTES = {
    "SPY   261218C00600000": {"assetMainType": "OPTION", "symbol": "SPY   261218C00600000", "realtime": True,
                              "quote": {"bidPrice": 5.1, "askPrice": 5.2, "bidSize": 12, "askSize": 30,
                                        "lastPrice": 5.15, "mark": 5.15, "quoteTime": QUOTE_T, "tradeTime": QUOTE_T - 9,
                                        "totalVolume": 1234, "openInterest": 5678, "delta": 0.52, "gamma": 0.03,
                                        "theta": -0.2, "vega": 0.3, "rho": 0.05, "volatility": 18.5}}}
EXPIRATIONS = {"expirationList": [{"expirationDate": "2026-12-18"}]}


class SchwabFirstCase(SchwabCase):
    def setUp(self):
        super().setUp()
        self.ds_env = patch.dict(os.environ, {"INVEST_DATA_SOURCE": ""})
        self.ds_env.start()
        data_source.set_resolver(None)
        self.db = Path(self.dir.name) / "db.sqlite3"
        migrate_database(self.db)

    def tearDown(self):
        data_source.set_resolver(None)
        self.ds_env.stop()
        super().tearDown()

    def chain_handler(self):
        return Handler({"/marketdata/v1/expirationchain": httpx.Response(200, json=EXPIRATIONS),
                        "/marketdata/v1/chains": httpx.Response(200, json=CHAIN),
                        "/marketdata/v1/quotes": httpx.Response(200, json=SCHWAB_OPTION_QUOTES)})


WEBULL_CHAIN = {"spot": 600.5, "spot_time": QUOTE_T, "dates": ["2026-12-18"], "expiry": "2026-12-18",
                "contracts": [dict(option_chain.contract("SPY261218C00600000"), source="Webull sandbox", time=QUOTE_T,
                                   delay=15, quote_time_ms=QUOTE_T, bid=5.0, ask=5.3)]}


class ChainTests(SchwabFirstCase):
    def run_chain(self, **kwargs):
        with patch.object(option_chain, "today", return_value=datetime(2026, 12, 16).date()), \
                patch.object(option_chain, "webull_chain", lambda *a: json.loads(json.dumps(WEBULL_CHAIN))) as _:
            return asyncio.run(option_chain.chain_async(self.db, "SPY", None, 1, None, **kwargs))

    def test_schwab_serves_by_default_with_greeks_sizes_and_age(self):
        schwab.set_client(self.logged_in(self.chain_handler()))
        data = self.run_chain()
        self.assertEqual(data["source"], "Schwab")
        info = data["data_source"]
        self.assertEqual((info["source"], info["requested"], info["reason"], info["delayed"]), ("schwab", "auto", None, False))
        self.assertIsInstance(info["quote_age_ms"], int)
        call = data["contracts"][0]
        for key in ("delta", "gamma", "theta", "vega", "imp_vol", "open_interest", "volume", "bid_size", "ask_size",
                    "quote_time_ms", "recv_ts_ms", "quote_age_ms"):
            self.assertIsNotNone(call[key], key)
        self.assertEqual(call["history"], [0.185])  # IV sample recorded

    def test_rate_limited_falls_back_to_webull_and_cools_down(self):
        handler = Handler({"/marketdata/v1/expirationchain": httpx.Response(429, json={})})
        schwab.set_client(self.logged_in(handler))
        data = self.run_chain()
        self.assertEqual((data["source"], data["data_source"]["reason"]), ("Webull sandbox", "rate_limited"))
        self.assertTrue(data["data_source"]["delayed"])
        calls = len(handler.requests)
        again = self.run_chain()
        self.assertEqual(again["data_source"]["reason"], "rate_limited")
        self.assertEqual(len(handler.requests), calls)  # cooldown: Schwab not asked again

    def test_unauthorized_never_calls_schwab(self):
        handler = Handler({})
        schwab.set_client(self.client(handler))
        data = self.run_chain()
        self.assertEqual(data["data_source"]["reason"], "unauthorized")
        self.assertEqual(handler.requests, [])

    def test_explicit_schwab_surfaces_errors(self):
        schwab.set_client(self.client(Handler({})))
        with self.assertRaises(schwab.SchwabError):
            self.run_chain(source="schwab")

    def test_sync_chain_without_bridge_uses_webull(self):
        schwab.set_client(self.logged_in(self.chain_handler()))
        with patch.object(option_chain, "webull_chain", lambda *a: json.loads(json.dumps(WEBULL_CHAIN))):
            data = option_chain.chain(self.db, "SPY", count=1)
        self.assertEqual(data["data_source"]["reason"], "no_loop")

    def test_sync_quotes_through_bridge_pass_gates_and_fill_missing_from_webull(self):
        client = self.logged_in(self.chain_handler())
        schwab.set_client(client)
        webull_rows = {"SPY261218P00600000": dict(option_chain.contract("SPY261218P00600000"), source="Webull")}
        with LoopThread() as loop, patch.object(option_chain, "_webull_quotes", lambda db, codes: {
                c: webull_rows[c] for c in codes}) as _:
            data_source.get_resolver().bind_loop(loop)
            try:
                rows = option_chain.quotes(self.db, ["SPY261218C00600000", "SPY261218P00600000"])
            finally:
                asyncio.run_coroutine_threadsafe(client.aclose(), loop).result(5)
                data_source.get_resolver().bind_loop(None)
        call = rows["SPY261218C00600000"]
        self.assertEqual((call["source"], call["bid_size"], call["ask_size"], call["time"], call["delay"]),
                         ("Schwab", 12, 30, QUOTE_T, 0))
        self.assertEqual((call["imp_vol"], call["open_interest"], call["history"]), (0.185, 5678, [0.185]))
        self.assertEqual(rows["SPY261218P00600000"]["source"], "Webull")
        now = datetime.fromtimestamp(NOW_MS / 1000, UTC)
        gate = risk.entry_gates(dict(call, recv_ts_ms=NOW_MS), now=now, spot_time_ms=QUOTE_T - 400)
        self.assertTrue(gate.ok, gate.codes)
        stale = risk.entry_gates(dict(call, recv_ts_ms=NOW_MS), now=now, spot_time_ms=QUOTE_T - 60_000)
        self.assertIn("spot_option_desync", stale.codes)
        thin = risk.entry_gates(dict(call, bid_size=0, recv_ts_ms=NOW_MS), now=now, spot_time_ms=QUOTE_T)
        self.assertIn("bid_size_too_small", thin.codes)

    def test_webull_quote_rows_carry_quote_age(self):
        raw = [{"symbol": "SPY261218C00600000", "bid": 2.0, "ask": 2.05, "quote_time": QUOTE_T}]
        with patch.object(option_chain.webull, "_market_request", lambda *a, **k: raw), \
                patch.object(option_chain.time, "time", lambda: NOW_MS / 1000):
            row = option_chain.quotes(self.db, ["SPY261218C00600000"], source="webull")["SPY261218C00600000"]
        self.assertEqual((row["recv_ts_ms"], row["quote_age_ms"]), (NOW_MS, NOW_MS - QUOTE_T))


class RouteTests(SchwabFirstCase):
    def setUp(self):
        super().setUp()
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from backend import option_routes
        app = FastAPI()
        app.include_router(option_routes.router)
        app.state.feed = type("Feed", (), {"db_path": self.db})()
        self.http = TestClient(app)

    def get_options(self, **params):
        with patch.object(option_chain, "today", return_value=datetime(2026, 12, 16).date()), \
                patch.object(option_chain, "webull_chain", lambda *a: json.loads(json.dumps(WEBULL_CHAIN))):
            return self.http.get("/api/options", params={"symbol": "SPY", "count": 1, **params})

    def test_options_default_is_schwab(self):
        schwab.set_client(self.logged_in(self.chain_handler()))
        body = self.get_options().json()
        self.assertEqual((body["source"], body["data_source"]["source"]), ("Schwab", "schwab"))

    def test_options_fallback_states_reason(self):
        schwab.set_client(self.client(Handler({})))
        response = self.get_options()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((response.json()["source"], response.json()["data_source"]["reason"]),
                         ("Webull sandbox", "unauthorized"))
        self.assertEqual(self.get_options(source="webull").json()["data_source"]["reason"], "override")
        self.assertEqual(self.get_options(source="schwab").status_code, 503)

    def test_data_source_route(self):
        schwab.set_client(self.client(Handler({})))
        body = self.http.get("/api/data-source").json()
        self.assertEqual((body["source"], body["reason"], body["schwab_state"]), ("webull", "unauthorized", "needs_login"))


FUTURE = "SPY271217"  # far-dated so the builders never see an expired contract


class PreviewOrderTests(SchwabFirstCase):
    def setUp(self):
        super().setUp()
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from backend import option_routes
        app = FastAPI()
        app.include_router(option_routes.router)
        self.http = TestClient(app)
        self.handler = Handler({})
        schwab.set_client(self.logged_in(self.handler))

    BODIES = [
        {"strategy": "single", "symbol": FUTURE + "C00600000", "instruction": "BUY_TO_OPEN", "quantity": 2, "price": "5.10"},
        {"strategy": "single", "symbol": FUTURE + "P00600000", "instruction": "SELL_TO_CLOSE", "quantity": 1,
         "order_type": "MARKET"},
        {"strategy": "otoco", "symbol": FUTURE + "C00600000", "quantity": 1, "price": "5.00", "target_price": "7.50",
         "stop_price": "3.50", "confirm": True},
        {"strategy": "vertical", "long_symbol": FUTURE + "C00600000", "short_symbol": FUTURE + "C00610000",
         "quantity": 3, "price": "4.20"},
    ]

    def preview_all(self):
        out = []
        for body in self.BODIES:
            response = self.http.post("/api/schwab/preview-order", json=body)
            self.assertEqual(response.status_code, 200, response.text)
            out.append(response.json())
        return out

    def test_preview_returns_payload_and_simulated_ack(self):
        single, market, otoco, vertical = self.preview_all()
        self.assertEqual(single["payload"]["orderLegCollection"][0]["instrument"]["symbol"], "SPY   271217C00600000")
        self.assertEqual((single["payload"]["price"], single["meta"]["contracts"]), ("5.10", 2))
        self.assertNotIn("price", market["payload"])
        self.assertEqual(otoco["payload"]["orderStrategyType"], "TRIGGER")
        self.assertEqual(otoco["meta"]["max_loss"], 150.0)
        self.assertEqual((vertical["payload"]["orderType"], vertical["meta"]["max_loss"]), ("NET_DEBIT", 1260.0))
        for result in (single, market, otoco, vertical):
            ack = result["acknowledgement"]
            self.assertEqual((ack["status"], ack["mode"], ack["sent"]), ("SIMULATED", "preview", False))
            self.assertTrue(ack["order_id"].startswith("preview-"))
            self.assertIn("Preview only: Bullward does not send Schwab orders.", result["warnings"])
        self.assertEqual(self.handler.requests, [])

    def test_preview_validation(self):
        bad = [
            {"strategy": "single", "symbol": FUTURE + "C00600000", "quantity": 1},                       # LIMIT, no price
            {"strategy": "otoco", "symbol": FUTURE + "C00600000", "quantity": 1, "price": "5", "target_price": "4",
             "stop_price": "3"},                                                                          # target below
            {"strategy": "vertical", "long_symbol": FUTURE + "C00600000", "quantity": 1, "price": "1"},  # missing leg
            {"strategy": "otoco", "symbol": FUTURE + "C00600000", "instruction": "SELL_TO_CLOSE", "quantity": 1,
             "price": "5", "target_price": "6", "stop_price": "4"},
        ]
        for body in bad:
            self.assertEqual(self.http.post("/api/schwab/preview-order", json=body).status_code, 400, body)
        self.assertEqual(self.http.post("/api/schwab/preview-order", json={"strategy": "single", "symbol": "SPY",
                                                                           "quantity": 1, "price": "1"}).status_code, 422)
        self.assertEqual(self.http.post("/api/schwab/preview-order", json={**self.BODIES[0], "quantity": 0}).status_code, 422)

    def test_no_send_even_with_live_orders_enabled(self):
        async def never(*args, **kwargs):
            raise AssertionError("an order send path was reached")

        for flags in ({"SCHWAB_LIVE_ORDERS": "", "SCHWAB_KILL_SWITCH": ""},
                      {"SCHWAB_LIVE_ORDERS": "1", "SCHWAB_KILL_SWITCH": "", "SCHWAB_ACCOUNT_HASH": "ABCDEF123456"}):
            with self.subTest(flags=flags), patch.dict(os.environ, flags), \
                    patch.object(schwab, "place_order", never), patch.object(schwab.SchwabClient, "request", never):
                for result in self.preview_all():
                    self.assertFalse(result["acknowledgement"]["sent"])
        self.assertEqual(self.handler.requests, [])

    def test_no_route_module_can_reach_an_order_send(self):
        """Static guard: only schwab.py defines place_order / the orders path; nothing else references them,
        so no FastAPI route (main.py, option_routes.py, lists.py, ...) can send a Schwab order."""
        backend = Path(schwab.__file__).parent
        offenders = []
        for path in backend.glob("*.py"):
            if path.name == "schwab.py":
                continue
            text = path.read_text(encoding="utf-8")
            if re.search(r"\bplace_order\b|\bORDERS_PATH\b|/trader/v1/accounts/", text):
                offenders.append(path.name)
        self.assertEqual(offenders, [])
        from backend import main
        for route in main.app.routes:
            endpoint = getattr(route, "endpoint", None)
            if endpoint is not None:
                self.assertNotIn("place_order", getattr(endpoint, "__code__", type("C", (), {"co_names": ()})).co_names)


# --------------------------------------------------------------------------- live feed

def inline(fn, *args, **kwargs):
    async def run():
        return fn(*args, **kwargs)
    return run()


def webull_message(symbol="AAPL", t=QUOTE_T, recv=NOW_MS):
    return {"id": symbol, "price": 200.0, "time": t, "kind": "stock_snapshot", "bid": 199.9, "ask": 200.1,
            "bid_size": 3, "ask_size": 4, "last": 200.0, "quote_time_ms": t, "recv_ts_ms": recv}


class FakeAdapter:
    """Stands in for WebullStreamAdapter: run() emits scripted quotes as 'streaming' and then waits."""

    def __init__(self, quotes=()):
        self.mode, self.quotes, self.calls = "disconnected", list(quotes), []
        self.symbols = set()

    async def subscribe(self, symbol):
        self.symbols.add(symbol)
        self.calls.append(("subscribe", symbol))

    async def unsubscribe(self, symbol):
        self.symbols.discard(symbol)
        self.calls.append(("unsubscribe", symbol))

    async def run(self, on_quote):
        self.calls.append("run")
        self.mode = "streaming"
        try:
            while self.quotes:
                await on_quote(self.quotes.pop(0))
            await asyncio.Event().wait()
        finally:
            self.calls.append("stopped")


class LiveFeedTests(unittest.TestCase):
    def test_observation_stores_provider_label_not_feed(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "obs.sqlite3"
            migrate_database(path)
            with patch.object(live_feed.asyncio, "to_thread", inline):
                asyncio.run(live_feed.LiveFeed(path)._record_quote({**webull_message(), "feed": "schwab"}))
                asyncio.run(live_feed.LiveFeed(path)._record_quote(webull_message(recv=NOW_MS + 1)))
            with closing(sqlite3.connect(path)) as db:
                rows = [json.loads(r[0]) for r in db.execute("SELECT source_message_json FROM observations ORDER BY id")]
        self.assertEqual([r["provider"] for r in rows], ["schwab", "webull"])
        self.assertTrue(all("feed" not in r for r in rows))

    def test_gates_between_webull_polling_and_schwab_stream(self):
        ok = [False]
        recorded = []
        adapter = FakeAdapter([webull_message(recv=NOW_MS + 5)])
        feed = live_feed.LiveFeed(Path("unused.sqlite3"), stream=adapter, stream_venue="schwab", stream_ok=lambda: ok[0])

        def record(db_path, message, received):
            recorded.append((message["provider"], feed.status))
            ok[0] = len(recorded) == 1   # after the first Webull poll Schwab becomes usable, then expires again

        async def snapshot(symbol):
            return webull_message(symbol)

        async def main():
            with patch.object(live_feed, "record_observation", record), \
                    patch.object(live_feed, "snapshot_async", snapshot), \
                    patch.object(live_feed, "STREAM_CHECK_SECONDS", 0.01), \
                    patch.object(live_feed.asyncio, "to_thread", inline):
                task = asyncio.create_task(feed.run(delay=0.01))
                for _ in range(500):
                    await asyncio.sleep(0.002)
                    if len(recorded) >= 3:
                        break
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        asyncio.run(main())
        self.assertEqual([p for p, _ in recorded[:3]], ["webull", "schwab", "webull"])
        self.assertEqual(recorded[0][1], "connecting")  # status is set after the write
        self.assertEqual(feed.status, "polling")
        self.assertIn("stopped", adapter.calls)
        self.assertIn(("unsubscribe", live_feed.SYMBOL), adapter.calls)

    def test_shared_feed_subscribes_and_reports_stream_status(self):
        adapter = FakeAdapter()
        adapter.mode = "streaming"
        feed = live_feed.LiveFeed(Path("unused.sqlite3"), "SPY", stream=adapter, stream_venue="schwab",
                                  stream_ok=lambda: True, shared=True)

        async def main():
            with patch.object(live_feed, "STREAM_CHECK_SECONDS", 0.01):
                task = asyncio.create_task(feed.run())
                for _ in range(50):
                    await asyncio.sleep(0.002)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        asyncio.run(main())
        self.assertEqual((feed.status, feed.provider), ("live", "schwab"))
        self.assertEqual(adapter.calls, [("subscribe", "SPY"), ("unsubscribe", "SPY")])  # never runs the adapter

    def test_schwab_fallback_labels_and_fills_from_webull(self):
        resolver, client = resolver_for("ok")

        class Client:
            calls = 0

            async def quotes(self, symbols):
                Client.calls += 1
                return {"SPY": {"symbol": "SPY", "bid": 600.0, "ask": 600.02, "bid_size": 80, "ask_size": 40,
                                "last": 600.01, "quote_time_ms": QUOTE_T, "trade_time_ms": QUOTE_T - 3,
                                "recv_ts_ms": NOW_MS}}

        async def snapshots(symbols):
            return {s: webull_message(s) for s in symbols}

        data_source.set_resolver(resolver)
        schwab.set_client(Client())
        try:
            with patch.object(webull, "snapshots_async", snapshots):
                out = asyncio.run(live_feed.schwab_fallback(("SPY", "AAPL")))
                self.assertEqual((out["SPY"]["feed"], out["AAPL"]["feed"]), ("schwab", "webull"))
                self.assertEqual((out["SPY"]["recv_ts_ms"], out["SPY"]["bid_size"]), (NOW_MS, 80))
                client._state = "expired"
                out = asyncio.run(live_feed.schwab_fallback(("SPY",)))
            self.assertEqual((out["SPY"]["feed"], Client.calls), ("webull", 1))
        finally:
            data_source.set_resolver(None)
            schwab.set_client(None)


# --------------------------------------------------------------------------- receipt time and size units

class FakeTime:
    def __init__(self, now):
        self.now = now

    def time(self):
        return self.now


class ReceiptTimeTests(unittest.TestCase):
    def test_rest_snapshots_stamp_after_the_response(self):
        clock = FakeTime(1_800_000_000.0)

        async def request(path, params, body=None, paper=False):
            clock.now += 2.0   # the request takes two seconds
            return [{"symbol": "AAPL", "price": "200", "last_trade_time": "1800000000900", "quote_time": "1800000001500"}]

        with patch.object(webull, "time", clock), patch.object(webull, "market_request_async", request):
            quote = asyncio.run(webull.snapshots_async(("AAPL",)))["AAPL"]
        self.assertEqual(quote["recv_ts_ms"], 1_800_000_002_000)
        self.assertGreaterEqual(quote["recv_ts_ms"], quote["quote_time_ms"])

    def test_stream_adapter_keeps_the_transport_receipt_time(self):
        raw = live_feed.to_webull_raw({"symbol": "SPY", "bid": 600.0, "ask": 600.02, "bid_size": 80, "ask_size": 40,
                                       "last": 600.01, "quote_time_ms": QUOTE_T, "trade_time_ms": QUOTE_T - 5,
                                       "recv_ts_ms": NOW_MS})
        self.assertEqual(raw["recv_ts_ms"], NOW_MS)

        class Transport:
            sent = False

            async def connect(self):
                pass

            async def disconnect(self):
                pass

            async def subscribe(self, symbols):
                pass

            async def unsubscribe(self, symbols):
                pass

            async def receive(self, timeout):
                if not Transport.sent:
                    Transport.sent = True
                    return raw
                await asyncio.sleep(timeout)
                raise TimeoutError

        got = []

        async def main():
            adapter = webull.WebullStreamAdapter(Transport(), heartbeat_seconds=0.01, stale_after=10)

            async def on_quote(quote):
                got.append(quote)

            with patch.object(webull, "time", FakeTime(1_900_000_000.0)):
                task = asyncio.create_task(adapter.run(on_quote))
                for _ in range(100):
                    await asyncio.sleep(0)
                    if got:
                        break
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        asyncio.run(main())
        self.assertEqual(got[0]["recv_ts_ms"], NOW_MS)   # not the later wall clock

    def test_schwab_stream_stamps_at_frame_receipt(self):
        transport = schwab_stream.SchwabStreamTransport(FakeClient(), wall_ms=lambda: NOW_MS)
        transport.wanted[schwab_stream.EQUITIES].add("SPY")
        transport._ingest({"data": [{"service": "LEVELONE_EQUITIES", "content": [
            {"key": "SPY", "1": 600.0, "2": 600.02, "3": 600.01, "4": 160, "5": 600, "34": QUOTE_T, "35": QUOTE_T - 5}]}]})
        quote = transport._queue.popleft()
        self.assertEqual((quote["recv_ts_ms"], quote["quote_age_ms"]), (NOW_MS, NOW_MS - QUOTE_T))


class SizeUnitTests(unittest.TestCase):
    """Live check 2026-12-16 (AAPL, SPY): Schwab REST and stream sizes are shares (40-600, multiples of the
    40-share round lot), matching Webull at the same price, so no scaling is applied."""

    def test_stream_sizes_are_shares(self):
        self.assertEqual(schwab_stream.SIZE_UNIT, "shares")
        fields = schwab_stream.decode_fields(schwab_stream.EQUITIES, {"4": 160, "5": 600})
        self.assertEqual((fields["bid_size"], fields["ask_size"]), (160, 600))
        option = schwab_stream.decode_fields(schwab_stream.OPTIONS, {"16": 12, "17": 30})
        self.assertEqual((option["bid_size"], option["ask_size"]), (12, 30))  # option sizes are contracts

    def test_rest_sizes_are_shares(self):
        quote = schwab.normalize_quote({"symbol": "AAPL", "assetMainType": "EQUITY",
                                        "quote": {"bidPrice": 327.33, "bidSize": 120, "askPrice": 327.36,
                                                  "askSize": 160, "quoteTime": QUOTE_T}}, NOW_MS)
        self.assertEqual((schwab.level_one(quote)["bid_size"], schwab.level_one(quote)["ask_size"]), (120, 160))

    def test_min_size_gate_uses_shares(self):
        quote = {"bid": 600.0, "ask": 600.02, "bid_size": 40, "ask_size": 40}
        rejects, _ = risk.check_sizes(quote, risk.LiquidityLimits(min_bid_size=100, min_ask_size=1))
        self.assertEqual([r.code for r in rejects], ["bid_size_too_small"])


# --------------------------------------------------------------------------- app wiring

class WiringTests(unittest.TestCase):
    def setUp(self):
        from backend import main
        self.main = main

    def test_schwab_stream_wanted_flags(self):
        cases = [({"INVEST_SCHWAB_STREAM": "0"}, True, False), ({"INVEST_SCHWAB_STREAM": "1"}, False, True),
                 ({}, True, True), ({}, False, False), ({"INVEST_DATA_SOURCE": "webull"}, True, False)]
        for env, configured, wanted in cases:
            base = {"INVEST_SCHWAB_STREAM": "", "INVEST_DATA_SOURCE": ""}
            with self.subTest(env=env, configured=configured), patch.dict(os.environ, {**base, **env}), \
                    patch.object(self.main.schwab, "configured", lambda: configured):
                if not env.get("INVEST_SCHWAB_STREAM"):
                    os.environ.pop("INVEST_SCHWAB_STREAM")
                self.assertEqual(self.main.schwab_stream_wanted(), wanted)

    def lifespan(self, env):
        venues = []
        adapter = FakeAdapter()

        async def adapter_for(venue, **options):
            venues.append(venue)
            return adapter if venue == "schwab" else None

        class Client:
            def state(self):
                return "ok"

            async def keep_fresh(self, stop, interval=60.0):
                await stop.wait()

            async def aclose(self):
                pass

        async def idle(*args, **kwargs):
            await asyncio.Event().wait()

        async def run():
            with TemporaryDirectory() as directory, patch.dict(os.environ, {
                    "INVEST_OBSERVATIONS_DB": str(Path(directory) / "t.sqlite3"), "INVEST_LIVE_FEED": "1",
                    "INVEST_WEBULL_STREAM": "", "INVEST_DATA_SOURCE": "", **env}), \
                    patch.object(self.main, "make_stream_adapter", adapter_for), \
                    patch.object(self.main.schwab, "configured", lambda: True), \
                    patch.object(self.main.schwab, "get_client", lambda: Client()), \
                    patch.object(self.main.venues, "monitor", idle), \
                    patch.object(self.main, "poll_order_quotes", idle), \
                    patch.object(self.main, "watch_paper_account", idle), \
                    patch.object(self.main, "run_exit_engine", idle), \
                    patch.object(self.main.EntryEngine, "run", idle), \
                    patch.object(live_feed.LiveFeed, "run", idle), \
                    patch.object(live_feed.LiveFeed, "run_bars", idle):
                async with self.main.app.router.lifespan_context(self.main.app):
                    await asyncio.sleep(0)
                    state = self.main.app.state
                    shared = self.main.chart_feed(self.main.app, "QQQ", False)  # any non-default symbol
                    inside = data_source.get_resolver()._loop is asyncio.get_running_loop()
                    result = (state.stream_venue, state.feed.stream, state.feed.stream_ok, shared, inside)
            return result, venues, data_source.get_resolver()._loop

        return asyncio.run(run())

    def test_lifespan_schwab_stream_default_on_and_shared(self):
        (venue, stream, stream_ok, shared, bound), venues, after = self.lifespan({"INVEST_SCHWAB_STREAM": "2"})
        self.assertEqual((venue, venues, bound, after), ("schwab", ["schwab"], True, None))
        self.assertIs(stream_ok, live_feed.schwab_stream_ok)
        self.assertTrue(shared.shared)
        self.assertIs(shared.stream, stream)

    def test_lifespan_schwab_stream_off(self):
        (venue, stream, _, shared, _), venues, _ = self.lifespan({"INVEST_SCHWAB_STREAM": "0"})
        self.assertEqual((venue, stream, venues, shared.stream), (None, None, [], None))


if __name__ == "__main__":
    unittest.main()
