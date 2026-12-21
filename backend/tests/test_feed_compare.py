"""Feed comparison harness, stream wiring and the /api/feeds/compare route. No test reaches the network."""

import asyncio
from unittest import mock
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from backend import feed_compare as fc
from backend import data_source, live_feed, schwab, webull

T0 = 1_800_000_000_000


def sample(recv, bid=100.0, ask=100.1, qt=None, last=100.05, bid_size=5, ask_size=7):
    return {"bid": bid, "ask": ask, "bid_size": bid_size, "ask_size": ask_size, "last": last,
            "quote_time_ms": qt, "recv_ts_ms": recv}


class FakeClock:
    def __init__(self, start=T0):
        self.now = start

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        for _ in range(20):  # let concurrent fake sources catch up before time moves on
            await asyncio.sleep(0)
        self.now += int(seconds * 1000)


class FakeTransport:
    """Scripted StreamTransport: each receive() advances the fake clock to the next message time."""

    def __init__(self, clock, messages):
        self.clock, self.messages, self.calls = clock, list(messages), []

    async def connect(self):
        self.calls.append("connect")

    async def disconnect(self):
        self.calls.append("disconnect")

    async def subscribe(self, symbols):
        self.calls.append(("subscribe", tuple(symbols)))

    async def unsubscribe(self, symbols):
        self.calls.append(("unsubscribe", tuple(symbols)))

    async def receive(self, timeout):
        await asyncio.sleep(0)
        if self.messages and self.messages[0][0] <= self.clock.now + timeout * 1000:
            at, message = self.messages.pop(0)
            self.clock.now = max(self.clock.now, at)
            return message
        self.clock.now += int(timeout * 1000)
        raise TimeoutError


class PureAggregationTests(unittest.TestCase):
    def test_percentile_and_median_never_invent_values(self):
        self.assertIsNone(fc.percentile([], 95))
        self.assertIsNone(fc.median([None]))
        self.assertEqual(fc.percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 95), 10)
        self.assertEqual(fc.percentile([10, 20, 30, 40], 50), 20)
        self.assertEqual(fc.median([3, 1, 2]), 2)

    def test_updates_skip_identical_repeats(self):
        samples = [sample(T0, qt=T0 - 10), sample(T0 + 1000, qt=T0 - 10), sample(T0 + 2000, bid=100.01, qt=T0 + 1900)]
        self.assertEqual([u["recv_ts_ms"] for u in fc.updates_of(samples)], [T0, T0 + 2000])

    def test_summary_metrics(self):
        samples = [
            sample(T0, qt=T0 - 100),
            sample(T0 + 1000, qt=T0 - 100),                     # repeat: not an update, still a staleness sample
            sample(T0 + 2000, bid=100.02, qt=T0 + 1700),
            sample(T0 + 3000, bid=100.2, ask=100.1, qt=T0 + 2950),   # crossed
            sample(T0 + 4000, bid=100.1, ask=100.1, qt=None, bid_size=None),  # locked, incomplete
        ]
        m = fc.summarize_samples(samples, 5.0)
        self.assertEqual(m["samples"], 5)
        self.assertEqual(m["updates"], 4)
        self.assertEqual(m["update_rate_hz"], 0.8)
        self.assertEqual(m["inter_arrival_ms"], {"median": 1000, "p95": 2000})
        self.assertEqual(m["latency_ms"]["n"], 3)
        self.assertEqual(m["latency_ms"]["median"], 100)
        self.assertEqual(m["latency_ms"]["p95"], 300)
        self.assertEqual(m["staleness_ms"]["n"], 4)
        self.assertEqual(m["staleness_ms"]["median"], 200)
        self.assertEqual(m["completeness_pct"]["quote_time_ms"], 80.0)
        self.assertEqual(m["completeness_pct"]["bid_size"], 80.0)
        self.assertEqual(m["complete_l1_pct"], 80.0)
        self.assertEqual((m["crossed"], m["locked"]), (1, 1))
        self.assertEqual(m["crossed_pct"], 20.0)
        self.assertEqual(fc.summarize_samples([], 5.0), {"samples": 0})

    def test_pooled_groups_do_not_interleave_arrivals(self):
        a = [sample(T0 + i * 1000, bid=100 + i) for i in range(3)]
        b = [sample(T0 + i * 1000 + 5, bid=200 + i) for i in range(3)]
        pooled = fc.summarize_groups([a, b], 3.0)
        self.assertEqual(pooled["inter_arrival_ms"]["median"], 1000)
        self.assertEqual(pooled["update_rate_hz"], 1.0)

    def test_agreement_against_median_mid(self):
        per_source = {
            "a": [sample(T0 + 500, bid=100.0, ask=100.0 + 0.02)],      # mid 100.01
            "b": [sample(T0 + 600, bid=100.0, ask=100.04)],            # mid 100.02
            "c": [sample(T0 + 700, bid=100.02, ask=100.04)],           # mid 100.03 -> reference = 100.02
        }
        out = fc.agreement(per_source, T0, T0 + 2000)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["points"], 2)
        self.assertEqual(out["sources"]["b"]["abs_bps_median"], 0.0)
        self.assertAlmostEqual(out["sources"]["a"]["abs_bps_median"], 1.0, places=2)
        self.assertAlmostEqual(out["sources"]["c"]["abs_bps_max"], 1.0, places=2)

    def test_agreement_needs_two_sources_and_ignores_stale_or_crossed(self):
        self.assertIn("fewer than two", fc.agreement({"a": [sample(T0)], "b": []}, T0, T0 + 3000)["status"])
        stale = {"a": [sample(T0)], "b": [sample(T0, bid=101, ask=100)]}  # b crossed -> no valid mid
        self.assertEqual(fc.agreement(stale, T0, T0 + 3000)["status"], "no overlapping valid quotes")
        old = fc.agreement({"a": [sample(T0)], "b": [sample(T0)]}, T0, T0 + 10_000, max_age_ms=2000)
        self.assertEqual(old["points"], 2)

    def test_option_coverage(self):
        contracts = [
            {"bid": 1.0, "ask": 1.1, "delta": 0.5, "gamma": 0.1, "imp_vol": 0.2, "open_interest": 10, "volume": 3,
             "quote_time_ms": T0, "recv_ts_ms": T0 + 400},
            {"bid": 1.0, "ask": None, "delta": None, "imp_vol": 0.3, "quote_time_ms": T0, "recv_ts_ms": T0 + 600,
             "delay": 15},
        ]
        out = fc.option_coverage(contracts)
        self.assertEqual(out["contracts"], 2)
        self.assertEqual(out["coverage_pct"]["delta"], 50.0)
        self.assertEqual(out["coverage_pct"]["imp_vol"], 100.0)
        self.assertEqual(out["coverage_pct"]["theta"], 0.0)
        self.assertEqual(out["quote_age_ms_median"], 500)
        self.assertTrue(out["delayed"])
        self.assertEqual(fc.option_coverage([])["coverage_pct"]["delta"], None)

    def test_l1_sample_drops_trade_time_fallback(self):
        quote = {"bid": "1.5", "ask": 1.6, "bid_size": 3, "ask_size": 4, "price": 1.55, "quote_time_ms": T0}
        self.assertEqual(fc.l1_sample(quote, T0 + 5)["last"], 1.55)
        self.assertIsNone(fc.l1_sample(quote, T0 + 5, native_quote_time=False)["quote_time_ms"])

    def test_parse_symbols_bounds(self):
        self.assertEqual(fc.parse_symbols("aapl, spy,AAPL"), ("AAPL", "SPY"))
        with self.assertRaises(ValueError):
            fc.parse_symbols(",".join(f"S{i}" for i in range(11)))
        with self.assertRaises(ValueError):
            fc.parse_symbols("BAD SYMBOL")
        with self.assertRaises(ValueError):
            fc.parse_symbols("")


def webull_raw(symbol, bid, ask, at):
    return {"symbol": symbol, "price": str((bid + ask) / 2), "last_trade_time": at - 50, "quote_time": at - 20,
            "bid": str(bid), "ask": str(ask), "bid_size": "10", "ask_size": "12"}


class HarnessTests(unittest.TestCase):
    def run_compare(self, sources, chain_sources=None, seconds=5, options=False, clock=None):
        clock = clock or FakeClock()
        return asyncio.run(fc.compare_feeds(("AAPL", "SPY"), seconds, options=options, sources=sources,
                                            chain_sources=chain_sources, clock=clock, sleep=clock.sleep)), clock

    def test_rest_and_stream_sources_with_unavailable_reporting(self):
        clock = FakeClock()
        calls = []

        async def rest_fetch(symbols):
            calls.append(clock.now)
            recv = clock.now
            return {s: {**webull.normalize_snapshot([webull_raw(s, 100.0, 100.1, recv)], s, recv),
                        "_native_quote_time": True} for s in symbols}

        messages = [(T0 + 300 * i, webull_raw("AAPL", 100.0 + 0.01 * (i % 2), 100.1, T0 + 300 * i)) for i in range(1, 16)]
        messages.append((T0 + 400, {"symbol": "MSFT", "bid": 1, "ask": 2}))  # unsubscribed symbol ignored
        messages.append((T0 + 450, {"garbage": True}))                         # counted as an error
        messages.sort(key=lambda m: m[0])
        transport = FakeTransport(clock, messages)

        def unauthorized():
            raise fc.SourceUnavailable(fc.NOT_AUTHORIZED, "Schwab login required.")

        sources = [
            fc.PollSource("webull_rest", rest_fetch, interval=1.0),
            fc.StreamSource("webull_stream", lambda: transport),
            fc.PollSource("schwab_rest", rest_fetch, check=unauthorized),
            fc.StreamSource("schwab_stream", lambda: None),
        ]
        result, _ = self.run_compare(sources, clock=clock)
        src = result["sources"]
        self.assertEqual(src["webull_rest"]["status"], "ok")
        self.assertEqual(src["webull_rest"]["attempts"], len(calls))
        self.assertGreaterEqual(len(calls), 1)  # the stream fake also advances the shared clock
        self.assertEqual(src["webull_stream"]["status"], "ok")
        self.assertEqual(src["webull_stream"]["symbols"]["AAPL"]["samples"], 15)
        self.assertEqual(src["webull_stream"]["symbols"]["SPY"], {"samples": 0})
        self.assertEqual(src["webull_stream"]["error_kinds"], {"ValueError": 1})
        self.assertIn(("subscribe", ("AAPL", "SPY")), transport.calls)
        self.assertEqual(transport.calls[-1], "disconnect")
        self.assertEqual(src["schwab_rest"]["status"], "not authorized")
        self.assertEqual(src["schwab_rest"]["symbols"], {})
        self.assertIsNone(src["schwab_rest"]["availability_pct"])
        self.assertEqual(src["schwab_stream"]["status"], "not configured")
        self.assertEqual(result["agreement"]["AAPL"]["status"], "ok")
        self.assertIn("fewer than two", result["agreement"]["SPY"]["status"])
        text = fc.render_markdown(result)
        self.assertIn("| Schwab REST quote | not authorized |", text)
        self.assertIn("n/a (not authorized)", text)
        verdicts = {v["criterion"]: v["verdict"] for v in result["verdicts"]}
        self.assertIn("Schwab REST quote: not authorized", verdicts["L1 completeness"])
        self.assertIn("Webull stream", verdicts["Update rate"])
        json.dumps(result)  # structured output is JSON-serializable

    def test_rest_errors_and_unauthorized_midrun(self):
        clock = FakeClock()
        state = {"n": 0}

        async def flaky(symbols):
            state["n"] += 1
            if state["n"] == 1:
                raise webull.WebullError("limited", 429)
            if state["n"] == 3:
                raise fc.SourceUnavailable(fc.NOT_AUTHORIZED, "token revoked")
            return {"AAPL": {"bid": 1, "ask": 1.1, "last": 1.05}}

        result, _ = self.run_compare([fc.PollSource("webull_rest", flaky)], clock=clock)
        src = result["sources"]["webull_rest"]
        self.assertEqual(src["error_kinds"], {"limited": 1})
        self.assertEqual(src["status"], "not authorized")
        self.assertEqual(src["attempts"], 3)

    def test_rest_poll_cadence_and_receipt_after_response(self):
        clock = FakeClock()

        async def slow(symbols):
            clock.now += 200  # 200 ms round trip
            return {s: {"bid": 1, "ask": 1.1, "last": 1.05, "quote_time_ms": clock.now - 250} for s in symbols}

        result, _ = self.run_compare([fc.PollSource("webull_rest", slow, interval=1.0)], clock=clock)
        src = result["sources"]["webull_rest"]
        self.assertEqual((src["attempts"], src["successes"], src["availability_pct"]), (5, 5, 100.0))
        aapl = src["symbols"]["AAPL"]
        self.assertEqual(aapl["inter_arrival_ms"]["median"], 1000)
        self.assertEqual(aapl["staleness_ms"]["median"], 250)  # recv stamped after the response arrives

    def test_stream_connect_failure_detail_is_redacted(self):
        class WebullStreamError(RuntimeError):
            pass

        class Failing(FakeTransport):
            async def connect(self):
                raise WebullStreamError("connect refused for key-abcdef")

        with patch.dict(os.environ, {"WEBULL_API_KEY": "key-abcdef"}):
            result, _ = self.run_compare([fc.StreamSource("webull_stream", lambda: Failing(FakeClock(), []))])
        src = result["sources"]["webull_stream"]
        self.assertEqual(src["status"], "error")
        self.assertEqual(src["detail"], "WebullStreamError: connect refused for ***")
        self.assertNotIn("key-abcdef", json.dumps(result) + fc.render_markdown(result))

    def test_no_data_and_missing_module(self):
        async def empty(symbols):
            return {}

        missing = fc.StreamSource("webull_stream", fc._stream_factory("module_that_does_not_exist"))
        result, _ = self.run_compare([fc.PollSource("webull_rest", empty), missing])
        self.assertEqual(result["sources"]["webull_rest"]["status"], "no data")
        self.assertEqual(result["sources"]["webull_stream"]["status"], "not available")
        verdicts = {v["criterion"]: v["verdict"] for v in result["verdicts"]}
        self.assertTrue(verdicts["Latency (median recv - quote time)"].startswith("No source produced data"))

    def test_options_chains(self):
        async def chain(symbol):
            return {"expiry": "2026-12-18", "origin": "production", "requested": 2,
                    "contracts": [{"bid": 1, "ask": 1.1, "delta": 0.4, "imp_vol": 0.3, "open_interest": 5,
                                   "volume": 1, "quote_time_ms": T0, "recv_ts_ms": T0 + 100}]}

        def unauthorized():
            raise fc.SourceUnavailable(fc.NOT_AUTHORIZED, "login")

        chains = [fc.ChainSource("webull_chain", chain), fc.ChainSource("schwab_chain", chain, check=unauthorized)]
        result, _ = self.run_compare([], chain_sources=chains, options=True)
        self.assertEqual(result["options"]["AAPL"]["webull_chain"]["coverage_pct"]["delta"], 100.0)
        self.assertEqual(result["options"]["AAPL"]["schwab_chain"]["status"], "not authorized")
        text = fc.render_markdown(result)
        self.assertIn("Option chain coverage", text)
        self.assertIn("Greeks delta", {v["criterion"]: v["verdict"] for v in result["verdicts"]}["Options data coverage"])

    def test_default_sources_degrade_when_unconfigured(self):
        env = {"WEBULL_API_KEY": "", "WEBULL_API_SECRET": "", "SCHWAB_CLIENT_ID": "", "SCHWAB_CLIENT_SECRET": ""}
        with patch.dict(os.environ, env):
            schwab.set_client(None)
            try:
                result, _ = self.run_compare(None, options=True)
            finally:
                schwab.set_client(None)
        statuses = {n: s["status"] for n, s in result["sources"].items()}
        self.assertEqual(statuses, dict.fromkeys(("webull_rest", "webull_stream", "schwab_rest", "schwab_stream"),
                                                 "not configured"))
        self.assertEqual(result["options"]["SPY"]["schwab_chain"]["status"], "not configured")

    def test_schwab_needs_login_is_not_authorized(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"SCHWAB_CLIENT_ID": "id-x", "SCHWAB_CLIENT_SECRET": "sec-x"}):
            schwab.set_client(schwab.SchwabClient(path=Path(directory) / "none.json"))
            try:
                with self.assertRaises(fc.SourceUnavailable) as caught:
                    fc._schwab_check()
            finally:
                schwab.set_client(None)
        self.assertEqual(caught.exception.status, fc.NOT_AUTHORIZED)

    def test_webull_rest_fetch_marks_native_quote_time(self):
        rows = [webull_raw("AAPL", 100, 100.1, T0), {**webull_raw("SPY", 50, 50.1, T0), "quote_time": None}]

        async def request(path, params, body=None, paper=False):
            return rows

        with patch.object(webull, "market_request_async", request):
            out = asyncio.run(fc.webull_rest_fetch(("AAPL", "SPY")))
        self.assertTrue(out["AAPL"]["_native_quote_time"])
        self.assertFalse(out["SPY"]["_native_quote_time"])
        self.assertIsNone(fc.l1_sample(out["SPY"], T0, native_quote_time=False)["quote_time_ms"])

    def test_webull_rest_fetch_maps_auth_errors(self):
        async def request(path, params, body=None, paper=False):
            raise webull.WebullError("token", 401)

        with patch.object(webull, "market_request_async", request):
            with self.assertRaises(fc.SourceUnavailable) as caught:
                asyncio.run(fc.webull_rest_fetch(("AAPL",)))
        self.assertEqual(caught.exception.status, fc.NOT_AUTHORIZED)

    def test_generic_stream_quote_accepts_flat_l1(self):
        symbol, s = fc.generic_stream_quote({"symbol": "spy", "bid": 1, "ask": 2, "bid_size": 1, "ask_size": 1,
                                             "last": 1.5, "quote_time_ms": T0}, T0 + 10)
        self.assertEqual((symbol, s["quote_time_ms"], s["recv_ts_ms"]), ("SPY", T0, T0 + 10))


class StreamWiringTests(unittest.TestCase):
    def test_make_transport_tolerates_absent_module(self):
        with patch.dict(live_feed.STREAM_MODULES, {"webull": "module_that_does_not_exist"}):
            self.assertIsNone(asyncio.run(live_feed.make_stream_adapter("webull")))

    def test_make_stream_adapter_uses_factory(self):
        transport = FakeTransport(FakeClock(), [])
        fake = type("M", (), {"make_transport": staticmethod(lambda: transport)})
        with patch("importlib.import_module", return_value=fake):
            adapter = asyncio.run(live_feed.make_stream_adapter("webull"))
            schwab_adapter = asyncio.run(live_feed.make_stream_adapter("schwab"))
            none = type("M", (), {"make_transport": staticmethod(lambda: None)})
        self.assertIs(adapter.transport, transport)
        self.assertIsInstance(schwab_adapter.transport, live_feed.L1StreamShim)
        self.assertIs(schwab_adapter.fallback, live_feed.schwab_fallback)
        with patch("importlib.import_module", return_value=none):
            self.assertIsNone(asyncio.run(live_feed.make_stream_adapter("schwab")))

    def test_schwab_shim_normalizes_flat_quotes(self):
        raw = live_feed.to_webull_raw({"symbol": "SPY", "bid": 600.0, "ask": 600.02, "bid_size": 3, "ask_size": 4,
                                       "last": 600.01, "quote_time_ms": T0, "trade_time_ms": T0 - 5})
        quote = webull.normalize_stream_message(raw, T0 + 7)
        self.assertEqual((quote["id"], quote["bid"], quote["ask"], quote["bid_size"], quote["ask_size"]),
                         ("SPY", 600.0, 600.02, 3, 4))
        self.assertEqual((quote["last"], quote["quote_time_ms"], quote["recv_ts_ms"], quote["time"]),
                         (600.01, T0, T0 + 7, T0 - 5))
        webull_shape = {"symbol": "AAPL", "last_trade_time": T0}
        self.assertIs(live_feed.to_webull_raw(webull_shape), webull_shape)

    def test_schwab_fallback_never_raises(self):
        calls = []

        class Broken:
            def state(self):  # logged in, so the resolver really routes the fallback to Schwab
                return "ok"

            async def quotes(self, symbols):
                calls.append(list(symbols))
                raise schwab.SchwabError("login required", 401)

        async def no_webull(*args, **kwargs):  # keep the test offline even when Webull credentials are in the environment
            raise OSError("offline")

        data_source.set_resolver(None)
        schwab.set_client(Broken())
        try:
            with mock.patch("backend.webull.snapshots_async", no_webull), \
                    mock.patch.dict(os.environ, {"INVEST_DATA_SOURCE": "auto"}):
                self.assertEqual(asyncio.run(live_feed.schwab_fallback(("SPY",))), {})
        finally:
            schwab.set_client(None)
            data_source.set_resolver(None)
        self.assertEqual(calls, [["SPY"]])  # the Schwab error path was exercised, not skipped

    def test_stream_feeds_livefeed_and_closes(self):
        clock = FakeClock()
        transport = FakeTransport(clock, [(T0 + 100, webull_raw("AAPL", 100, 100.1, T0 + 100))])
        adapter = webull.WebullStreamAdapter(transport, heartbeat_seconds=0.01, stale_after=10)
        feed = live_feed.LiveFeed(Path("unused.sqlite3"), stream=adapter)
        recorded = []

        async def record(message):
            recorded.append(message)

        async def main():
            with patch.object(feed, "_record_quote", record):
                task = asyncio.create_task(feed.run())
                for _ in range(200):
                    await asyncio.sleep(0)
                    if recorded:
                        break
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        asyncio.run(main())
        self.assertEqual(recorded[0]["id"], "AAPL")
        self.assertIn("disconnect", transport.calls)


class RouteTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from backend import main
        self.main = main
        self.http = TestClient(main.app)  # no lifespan: no background feeds

    def test_route_validates_and_returns_result(self):
        seen = {}

        async def fake(symbols, seconds, options=False):
            seen.update(symbols=symbols, seconds=seconds, options=options)
            rec = fc.Recorder(["webull_rest"])
            return fc.build_result(symbols, rec, T0, T0 + int(seconds * 1000))

        with patch.object(fc, "compare_feeds", fake):
            ok = self.http.get("/api/feeds/compare", params={"symbols": "aapl,spy", "seconds": 5})
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertEqual(seen, {"symbols": ("AAPL", "SPY"), "seconds": 5.0, "options": False})
            self.assertEqual(ok.json()["sources"]["webull_rest"]["status"], "no data")
            self.assertIn("# Feed comparison", ok.json()["markdown"])
            self.assertEqual(self.http.get("/api/feeds/compare", params={"seconds": 4}).status_code, 422)
            self.assertEqual(self.http.get("/api/feeds/compare", params={"seconds": 121}).status_code, 422)
            many = ",".join(f"S{i}" for i in range(11))
            self.assertEqual(self.http.get("/api/feeds/compare", params={"symbols": many, "seconds": 5}).status_code, 422)
            foreign = self.http.get("/api/feeds/compare", params={"seconds": 5}, headers={"origin": "https://evil.example"})
            self.assertEqual(foreign.status_code, 403)

    def test_single_in_flight(self):
        async def main_():
            gate = asyncio.Event()

            async def slow(symbols, seconds, options=False):
                await gate.wait()
                return fc.build_result(symbols, fc.Recorder([]), T0, T0 + 5000)

            from starlette.requests import Request
            request = Request({"type": "http", "headers": []})
            with patch.object(fc, "compare_feeds", slow):
                first = asyncio.create_task(self.main.compare_feeds(request, "AAPL", 5, False))
                await asyncio.sleep(0)
                with self.assertRaises(self.main.HTTPException) as caught:
                    await self.main.compare_feeds(request, "AAPL", 5, False)
                gate.set()
                body = await first
            return caught.exception.status_code, body

        status, body = asyncio.run(main_())
        self.assertEqual(status, 409)
        self.assertEqual(body["symbols"], ["AAPL"])

    def test_lifespan_defaults_start_no_stream(self):
        async def run():
            with TemporaryDirectory() as directory, patch.dict(os.environ, {
                    "INVEST_OBSERVATIONS_DB": str(Path(directory) / "t.sqlite3"), "INVEST_LIVE_FEED": "0",
                    "INVEST_WEBULL_STREAM": "1"}):
                async with self.main.app.router.lifespan_context(self.main.app):
                    return self.main.app.state.feed.stream, self.main.app.state.stream_venue

        self.assertEqual(asyncio.run(run()), (None, None))

    def test_lifespan_opt_in_stream_and_clean_shutdown(self):
        transport = FakeTransport(FakeClock(), [])
        closed = []

        async def adapter_for(venue, **options):
            return webull.WebullStreamAdapter(transport) if venue == "webull" else None

        class Client:
            async def keep_fresh(self, stop, interval=60.0):
                await stop.wait()

            async def aclose(self):
                closed.append(True)

        async def idle(*args, **kwargs):
            await asyncio.Event().wait()

        async def run():
            with TemporaryDirectory() as directory, patch.dict(os.environ, {
                    "INVEST_OBSERVATIONS_DB": str(Path(directory) / "t.sqlite3"), "INVEST_LIVE_FEED": "1",
                    "INVEST_WEBULL_STREAM": "1", "INVEST_SCHWAB_STREAM": "1"}), \
                    patch.object(self.main, "make_stream_adapter", adapter_for), \
                    patch.object(self.main.schwab, "get_client", lambda: Client()), \
                    patch.object(self.main.venues, "monitor", idle), \
                    patch.object(self.main, "poll_order_quotes", idle), \
                    patch.object(self.main, "watch_paper_account", idle), \
                    patch.object(self.main, "run_exit_engine", idle), \
                    patch.object(self.main.EntryEngine, "run", idle), \
                    patch.object(live_feed.LiveFeed, "run_bars", idle):
                async with self.main.app.router.lifespan_context(self.main.app):
                    for _ in range(20):
                        await asyncio.sleep(0)
                    return self.main.app.state.stream_venue, self.main.app.state.feed.stream

        venue, stream = asyncio.run(run())
        self.assertEqual(venue, "webull")
        self.assertIs(stream.transport, transport)
        self.assertIn("connect", transport.calls)
        self.assertEqual(transport.calls[-1], "disconnect")
        self.assertEqual(closed, [True])

    def test_lifespan_drains_in_flight_standing_and_scanner_threads_on_shutdown(self):
        from datetime import timedelta
        import threading
        from backend import quick_scanner, standing

        started_standing = threading.Event()
        started_scanner = threading.Event()
        release = threading.Event()
        events = []

        def slow_checkpoint(db):
            started_standing.set()
            release.wait(timeout=5)
            events.append("standing_done")

        def slow_profiles(db):
            started_scanner.set()
            release.wait(timeout=5)
            events.append("scanner_done")
            return []

        class Client:
            async def keep_fresh(self, stop, interval=60.0):
                await stop.wait()

            async def aclose(self):
                events.append("client_closed")

        async def idle(*args, **kwargs):
            await asyncio.Event().wait()

        async def run():
            with TemporaryDirectory() as directory, patch.dict(os.environ, {
                    "INVEST_OBSERVATIONS_DB": str(Path(directory) / "t.sqlite3"), "INVEST_LIVE_FEED": "1",
                    "INVEST_WEBULL_STREAM": "0", "INVEST_SCHWAB_STREAM": "0"}), \
                    patch.object(self.main.schwab, "get_client", lambda: Client()), \
                    patch.object(self.main.venues, "monitor", idle), \
                    patch.object(self.main, "poll_order_quotes", idle), \
                    patch.object(self.main, "watch_paper_account", idle), \
                    patch.object(self.main, "run_exit_engine", idle), \
                    patch.object(self.main.EntryEngine, "run", idle), \
                    patch.object(live_feed.LiveFeed, "run", idle), \
                    patch.object(live_feed.LiveFeed, "run_bars", idle), \
                    patch.object(standing, "checkpoint", slow_checkpoint), \
                    patch.object(quick_scanner, "_profiles", slow_profiles), \
                    patch.object(quick_scanner, "trading_bounds",
                                 lambda now: (now - timedelta(minutes=10), now + timedelta(minutes=10))):
                async with self.main.app.router.lifespan_context(self.main.app):
                    for _ in range(200):
                        if started_standing.is_set() and started_scanner.is_set():
                            break
                        await asyncio.sleep(0.01)
                    self.assertTrue(started_standing.is_set())
                    self.assertTrue(started_scanner.is_set())
                    threading.Timer(0.05, release.set).start()

        asyncio.run(run())
        self.assertIn("standing_done", events)
        self.assertIn("scanner_done", events)
        self.assertIn("client_closed", events)
        self.assertLess(events.index("standing_done"), events.index("client_closed"))
        self.assertLess(events.index("scanner_done"), events.index("client_closed"))


if __name__ == "__main__":
    unittest.main()
