"""Regression tests for the Wave 6 review findings fixed by worker fix-review-a. Deterministic, no network.

HIGH 1   delayed/stale option quotes never drive Tier 1 price exits; sandbox rows are labeled delayed; Schwab
         partial answers tag Webull-filled codes and only count as success when non-empty.
HIGH 2   stream subscribe/unsubscribe socket errors do not kill feeds; adapter mode resets after cancel;
         dead quote workers restart; shared feeds stop claiming a provider when not streaming.
MEDIUM 7 delayed flag survives to_webull_raw/normalize; Schwab stream staleness cools Schwab down; the Webull
         error backoff is capped while waiting to switch back to the stream; Schwab login wakes feeds.
LOW 9    a local SQLite error in record_iv() is not a Schwab failure.
LOW 10   recv_ts_ms validation rejects bool and non-finite values.
"""
import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
import json
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from backend import data_source, live_feed, main, option_chain, option_routes, paper_automation as pa, risk
from backend import schwab_stream, webull
from backend.paper import transaction
from backend.risk import EASTERN
from backend.tests.test_wave2_automation import NOW, NOW_MS, Case, asgi

CODE = "SPY261218C00500000"
OTHER = "SPY261218P00500000"


# --------------------------------------------------------------------------- HIGH 1: exit engine


class DelayedQuoteExitTests(Case):
    def setUp(self):
        super().setUp()
        self.submitted = []

    def hold_contracts(self, qty=2):
        with transaction(self.db) as c:
            c.execute("INSERT OR REPLACE INTO contracts VALUES ('live', ?, ?, '1000', '5.0', ?)",
                      (CODE, qty, NOW.isoformat()))

    def submit(self, db, book, code, option, side, qty, limit, ref, job=None):
        self.submitted.append((side, qty, limit))
        with transaction(db) as c:
            c.execute("DELETE FROM contracts WHERE book=? AND code=?", (book, code))
            c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",
                      (ref, book, code, side, qty, str(limit), "filled", NOW.isoformat(), None))
        return "filled", f"{side} {qty} {code} at {limit}"

    @staticmethod
    def quotes(bid, *, at=NOW_MS, **extra):
        return lambda codes: {c: {"bid": bid, "ask": bid + 0.05, "time": at, "quote_time_ms": at, **extra}
                              for c in codes}

    def long_call(self):
        """Opened on real-time Schwab at $5.00 with a $3.25 stop (35%)."""
        self.hold_contracts()
        _, row = self.position(code=CODE, instrument="option", entry=5.0, quantity=2,
                               plan=risk.build_exit_plan(5.0, stop_pct=0.35, take_profit_pct=0.5, expiry="2026-12-19"))
        return row

    def test_delayed_sandbox_bid_below_stop_does_not_route_a_false_stop(self):
        row = self.long_call()
        delayed = self.quotes(3.10, source="Webull sandbox", delay=15, delayed=True)
        self.assertEqual(pa.monitor_exits(self.db, now=NOW, option_quotes=delayed, submit=self.submit), [])
        self.assertEqual(self.submitted, [])
        self.assertEqual(self.rows("SELECT status FROM automation_positions")[0]["status"], "open")
        # The same bid from a real-time quote does stop out.
        events = pa.monitor_exits(self.db, now=NOW, option_quotes=self.quotes(3.10, source="Schwab", delay=0),
                                  submit=self.submit)
        self.assertIn((row["id"], "stop_loss", "closed"), events)

    def test_sandbox_source_alone_counts_as_delayed(self):
        self.long_call()
        self.assertEqual(pa.monitor_exits(self.db, now=NOW, option_quotes=self.quotes(3.10, source="Webull sandbox"),
                                          submit=self.submit), [])
        self.assertEqual(self.submitted, [])

    def test_stale_real_time_quote_does_not_stop_or_move_high_water(self):
        self.long_call()
        old = NOW_MS - 5 * 60_000
        self.assertEqual(pa.monitor_exits(self.db, now=NOW, option_quotes=self.quotes(3.10, at=old),
                                          submit=self.submit), [])
        self.assertEqual(pa.monitor_exits(self.db, now=NOW, option_quotes=self.quotes(6.50, at=old),
                                          submit=self.submit), [])
        self.assertEqual(self.submitted, [])
        self.assertEqual(self.rows("SELECT high_water FROM automation_positions")[0]["high_water"], 5.0)

    def test_delayed_quote_does_not_raise_high_water(self):
        self.long_call()
        pa.monitor_exits(self.db, now=NOW, option_quotes=self.quotes(6.50, delayed=True), submit=self.submit)
        self.assertEqual(self.rows("SELECT high_water FROM automation_positions")[0]["high_water"], 5.0)

    def test_zero_dte_flatten_still_honored_on_delayed_quote(self):
        self.hold_contracts()
        _, row = self.position(code=CODE, instrument="option", entry=2.0, quantity=2,
                               plan=risk.build_exit_plan(2.0, stop_pct=0.25, take_profit_pct=0.3, trail_pct=0.15,
                                                         expiry="2026-12-18", now=NOW))
        after = datetime(2026, 12, 18, 15, 31, tzinfo=EASTERN)
        events = pa.monitor_exits(self.db, now=after,
                                  option_quotes=self.quotes(2.1, source="Webull sandbox", delay=15, delayed=True),
                                  submit=self.submit)
        self.assertIn((row["id"], "zero_dte_flatten", "unresolved_exit"), events)
        self.assertEqual(self.submitted, [])
        pos = self.rows("SELECT status, sizing FROM automation_positions WHERE id=?", row["id"])[0]
        self.assertEqual(pos["status"], "unresolved_exit")
        request = json.loads(pos["sizing"])["exit_request"]
        self.assertEqual((request["reason"], request["limit"]), ("zero_dte_flatten", "1.89"))   # 10% under the delayed 2.10 bid

    def test_time_cutoff_still_honored_on_stale_quote(self):
        self.hold_contracts()
        cutoff = NOW - timedelta(minutes=1)
        _, row = self.position(code=CODE, instrument="option", entry=5.0, quantity=2,
                               plan=risk.build_exit_plan(5.0, stop_pct=0.35, expiry="2026-12-19", time_cutoff=cutoff))
        events = pa.monitor_exits(self.db, now=NOW, option_quotes=self.quotes(4.0, at=NOW_MS - 10 * 60_000),
                                  submit=self.submit)
        self.assertIn((row["id"], "time_cutoff", "unresolved_exit"), events)
        self.assertEqual(self.submitted, [])
        pos = self.rows("SELECT status, sizing FROM automation_positions WHERE id=?", row["id"])[0]
        self.assertEqual(pos["status"], "unresolved_exit")
        self.assertEqual(json.loads(pos["sizing"])["exit_request"]["reason"], "time_cutoff")

    def test_price_exit_refuses_a_delayed_limit(self):
        row = dict(instrument="option", code=CODE)
        delayed = {CODE: {"bid": 3.1, "time": NOW_MS, "delayed": True}}
        self.assertIsNone(pa._exit_price(self.db, row, delayed, "stop_loss", NOW))
        self.assertEqual(pa._exit_price(self.db, row, delayed, "zero_dte_flatten", NOW), Decimal("2.79"))   # 10% under


# --------------------------------------------------------------------------- HIGH 1 / LOW 9: option_chain


class SpyResolver(data_source.Resolver):
    """Schwab authorized; run_sync drives the coroutine on a private loop (no app loop in tests)."""

    def __init__(self):
        super().__init__(client_factory=lambda: SimpleNamespace(state=lambda: "ok"))
        self.successes, self.failures = 0, []

    def run_sync(self, factory, timeout=1.0):
        return asyncio.run(factory())

    def note_success(self):
        self.successes += 1
        super().note_success()

    def note_failure(self, error):
        self.failures.append(error)
        return super().note_failure(error)


def schwab_row(code):
    return option_chain.schwab_row(code, {"bid": 2.0, "ask": 2.1, "last": 2.05, "quote_time_ms": NOW_MS,
                                          "recv_ts_ms": NOW_MS, "imp_vol": 0.2})


class OptionChainSourceTests(Case):
    def setUp(self):
        super().setUp()
        self.resolver = SpyResolver()
        data_source.set_resolver(self.resolver)
        self.addCleanup(data_source.set_resolver, None)
        self.env_mode = patch.dict("os.environ", {"INVEST_DATA_SOURCE": "auto"})
        self.env_mode.start()
        self.addCleanup(self.env_mode.stop)

    def webull_raw(self, *codes):
        return [{"symbol": c, "bid": 1.0, "ask": 1.1, "price": 1.05, "quote_time": NOW_MS} for c in codes]

    def sandbox_only(self, raw):
        def request(path, params, body=None, *, paper=False):
            if not paper:
                raise webull.WebullError("unconfigured")
            return raw
        return request

    def test_sandbox_rows_default_to_15_minute_delay_and_describe_says_delayed(self):
        with patch.object(option_chain.webull, "_market_request", self.sandbox_only(self.webull_raw(CODE))):
            row = option_chain._webull_quotes(self.db, [CODE])[CODE]
        self.assertEqual((row["source"], row["delay"], row["delayed"]), ("Webull sandbox", 15, True))
        described = option_chain.describe({"contracts": [row]}, data_source.Choice("webull", "auto", "rate_limited"))
        self.assertTrue(described["data_source"]["delayed"])
        self.assertEqual(described["source"], "Webull sandbox")
        # A sandbox row without the delay field (e.g. built elsewhere) still marks the chain delayed.
        bare = {"source": "Webull sandbox", "time": NOW_MS}
        self.assertTrue(option_chain.describe({"contracts": [bare]}, data_source.Choice("webull", "auto"))
                        ["data_source"]["delayed"])

    def test_sandbox_rows_stay_delayed_even_when_they_claim_no_delay(self):
        raw = [dict(self.webull_raw(CODE)[0], delay_minutes=0)]
        with patch.object(option_chain.webull, "_market_request", self.sandbox_only(raw)):
            row = option_chain._webull_quotes(self.db, [CODE])[CODE]
        self.assertTrue(row["delayed"])

    def test_live_webull_rows_are_not_marked_delayed(self):
        with patch.object(option_chain.webull, "_market_request", lambda *a, **k: self.webull_raw(CODE)):
            row = option_chain._webull_quotes(self.db, [CODE])[CODE]
        self.assertEqual((row["source"], row["delayed"]), ("Webull", False))

    def test_partial_schwab_answer_tags_webull_rows_missing(self):
        async def partial(codes, client=None):
            return {CODE: schwab_row(CODE)}
        with patch.object(option_chain, "schwab_quotes", partial), \
                patch.object(option_chain.webull, "_market_request", lambda *a, **k: self.webull_raw(OTHER)):
            rows = option_chain.quotes(self.db, [CODE, OTHER])
        self.assertEqual(rows[CODE]["source"], "Schwab")
        self.assertNotIn("fallback_reason", rows[CODE])
        self.assertEqual((rows[OTHER]["source"], rows[OTHER]["fallback_reason"]), ("Webull", "missing"))
        self.assertEqual(self.resolver.successes, 1)

    def test_empty_schwab_answer_is_not_a_success(self):
        self.resolver.note_failure("unavailable")
        self.resolver._cooldown = None   # cooled down earlier; now Schwab is chosen again
        self.resolver.failures.clear()

        async def empty(codes, client=None):
            return {}
        with patch.object(option_chain, "schwab_quotes", empty), \
                patch.object(option_chain.webull, "_market_request", lambda *a, **k: self.webull_raw(CODE)):
            rows = option_chain.quotes(self.db, [CODE])
        self.assertEqual(self.resolver.successes, 0)
        self.assertEqual(rows[CODE]["fallback_reason"], "missing")

    def test_local_sqlite_error_in_record_iv_is_not_a_schwab_failure(self):
        async def served(codes, client=None):
            return {c: schwab_row(c) for c in codes}

        def broken(db, rows):
            raise sqlite3.OperationalError("database is locked")
        with patch.object(option_chain, "schwab_quotes", served), patch.object(option_chain, "record_iv", broken), \
                patch.object(option_chain, "_webull_quotes", side_effect=AssertionError("no Webull fallback")):
            rows = option_chain.quotes(self.db, [CODE])
        self.assertEqual(rows[CODE]["source"], "Schwab")
        self.assertEqual(self.resolver.failures, [])
        self.assertIsNone(self.resolver.cooldown())


# --------------------------------------------------------------------------- HIGH 2 / LOW 10: stream adapter


class FakeTransport:
    def __init__(self, messages=(), fail_subscribe=None, fail_unsubscribe=False):
        self.messages = list(messages)
        self.fail_subscribe = fail_subscribe
        self.fail_unsubscribe = fail_unsubscribe
        self.connects, self.subscribed = 0, []

    async def connect(self):
        self.connects += 1

    async def disconnect(self):
        pass

    async def subscribe(self, symbols):
        if self.fail_subscribe and tuple(symbols) == (self.fail_subscribe,):
            self.fail_subscribe = None   # fail once, for this single-symbol add
            raise OSError("socket closed")
        self.subscribed.append(tuple(symbols))

    async def unsubscribe(self, symbols):
        if self.fail_unsubscribe:
            raise OSError("socket closed")

    async def receive(self, timeout):
        if self.messages:
            return self.messages.pop(0)
        await asyncio.sleep(0.001)
        raise TimeoutError


async def no_sleep(_seconds):
    await asyncio.sleep(0)


async def no_fallback(_symbols):
    return {}


async def until(condition, limit=2.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    while not condition():
        if loop.time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.001)


def stream_message(**extra):
    return {"symbol": "AAPL", "price": 190.0, "last_trade_time": NOW_MS, "quote_time": NOW_MS, **extra}


class StreamAdapterTests(unittest.TestCase):
    def adapter(self, transport):
        return webull.WebullStreamAdapter(transport, heartbeat_seconds=0.01, stale_after=60.0, sleep=no_sleep,
                                          fallback=no_fallback)

    def test_subscribe_socket_error_marks_disconnected_instead_of_raising(self):
        async def scenario():
            adapter = self.adapter(FakeTransport(fail_subscribe="MSFT", fail_unsubscribe=True))
            adapter.connected = True
            await adapter.subscribe("MSFT")
            self.assertFalse(adapter.connected)
            self.assertIn("MSFT", adapter.symbols)
            adapter.connected = True
            await adapter.unsubscribe("MSFT")
            self.assertFalse(adapter.connected)
            self.assertNotIn("MSFT", adapter.symbols)
        asyncio.run(scenario())

    def test_failed_subscribe_reconnects_and_resubscribes_everything(self):
        async def scenario():
            transport = FakeTransport(fail_subscribe="MSFT")
            adapter = self.adapter(transport)
            await adapter.subscribe("AAPL")
            task = asyncio.create_task(adapter.run(lambda q: asyncio.sleep(0)))
            await until(lambda: adapter.connected)
            await adapter.subscribe("MSFT")
            await until(lambda: transport.connects >= 2 and ("AAPL", "MSFT") in transport.subscribed)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        asyncio.run(scenario())

    def test_cancel_resets_mode_to_disconnected(self):
        async def scenario():
            adapter = self.adapter(FakeTransport())
            task = asyncio.create_task(adapter.run(lambda q: asyncio.sleep(0)))
            await until(lambda: adapter.mode == "streaming")
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.assertEqual((adapter.mode, adapter.connected), ("disconnected", False))
        asyncio.run(scenario())

    def test_non_finite_or_bool_recv_ts_is_replaced_by_receipt_time(self):
        async def scenario(stamp):
            quotes = []
            adapter = self.adapter(FakeTransport([stream_message(recv_ts_ms=stamp)]))

            async def on_quote(quote):
                quotes.append(quote)
            task = asyncio.create_task(adapter.run(on_quote))
            await until(lambda: quotes)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return quotes[0]["recv_ts_ms"]
        for stamp in (float("nan"), float("inf"), True):
            self.assertGreater(asyncio.run(scenario(stamp)), 1_000_000_000_000, stamp)

    def test_valid_ms(self):
        for value in (True, False, float("nan"), float("inf"), -1, 0, "5", None):
            self.assertFalse(webull.valid_ms(value), value)
        self.assertTrue(webull.valid_ms(NOW_MS))
        self.assertTrue(webull.valid_ms(float(NOW_MS)))


# --------------------------------------------------------------------------- HIGH 2: LiveFeed and workers


class FakeAdapter:
    def __init__(self, mode="streaming", failures=1):
        self.mode = mode
        self.failures = failures
        self.subscribes = 0

    async def subscribe(self, symbol):
        self.subscribes += 1
        if self.failures:
            self.failures -= 1
            raise OSError("socket closed")

    async def unsubscribe(self, symbol):
        pass

    async def run(self, on_quote):
        await asyncio.Event().wait()


class LiveFeedStreamTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("STREAM_RETRY_SECONDS", (0.0, 0.0)), ("STREAM_CHECK_SECONDS", 0.005)):
            patcher = patch.object(live_feed, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_subscribe_error_does_not_end_the_feed(self):
        async def scenario():
            stream = FakeAdapter(failures=1)
            feed = live_feed.LiveFeed(":memory:", "MSFT", stream=stream, stream_venue="schwab", shared=True)
            task = asyncio.create_task(feed.run())
            await until(lambda: stream.subscribes >= 2 and feed.status == "live")
            self.assertFalse(task.done())
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        asyncio.run(scenario())

    def test_shared_feed_drops_provider_when_stream_is_not_streaming(self):
        async def scenario():
            stream = FakeAdapter(mode="streaming", failures=0)
            feed = live_feed.LiveFeed(":memory:", "MSFT", stream=stream, stream_venue="schwab", shared=True)
            task = asyncio.create_task(feed.run())
            await until(lambda: feed.provider == "schwab")
            stream.mode = "disconnected"
            await until(lambda: feed.provider is None and feed.status == "polling")
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        asyncio.run(scenario())

    def test_webull_error_wait_is_capped_while_waiting_for_the_stream(self):
        async def scenario():
            calls = []

            async def fetch(symbol):
                calls.append(symbol)
                raise webull.WebullError("unavailable")
            feed = live_feed.LiveFeed(":memory:", "MSFT")
            await asyncio.wait_for(feed._poll(fetch, 5, until=lambda: len(calls) >= 2), 2)
            self.assertEqual(len(calls), 2)
        asyncio.run(scenario())


class OrderQuoteWorkerTests(unittest.TestCase):
    def test_dead_quote_worker_is_restarted(self):
        runs = []

        class Feed:
            db_path = ":memory:"

            async def run(self):
                runs.append(1)
                if len(runs) == 1:
                    raise OSError("socket closed")
                await asyncio.Event().wait()

        feed = Feed()
        app = SimpleNamespace(state=SimpleNamespace(feed=feed, chart_feeds={}, order_views={}))

        async def scenario():
            task = asyncio.create_task(main.poll_order_quotes(app))
            await until(lambda: len(runs) >= 2)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        with patch.object(main, "watched_symbols", lambda db: {"MSFT"}), \
                patch.object(main, "automation_symbols", lambda db: set()), \
                patch.object(main, "chart_feed", lambda application, symbol, paper: feed), \
                patch.object(main, "ORDER_QUOTE_POLL_SECONDS", 0.005):
            asyncio.run(scenario())
        self.assertGreaterEqual(len(runs), 2)


# --------------------------------------------------------------------------- MEDIUM 7


class DelayedFlagAndStaleTests(unittest.TestCase):
    def test_delayed_flag_survives_to_webull_raw_and_normalize(self):
        quote = {"symbol": "AAPL", "bid": 189.9, "ask": 190.1, "last": 190.0, "quote_time_ms": NOW_MS,
                 "trade_time_ms": NOW_MS, "recv_ts_ms": NOW_MS, "delayed": True}
        raw = live_feed.to_webull_raw(quote)
        self.assertTrue(raw["delayed"])
        self.assertTrue(webull.normalize_stream_message(raw, NOW_MS)["delayed"])
        real_time = webull.normalize_stream_message(live_feed.to_webull_raw({**quote, "delayed": False}), NOW_MS)
        self.assertNotIn("delayed", real_time)

    def test_to_webull_raw_drops_invalid_recv_ts(self):
        for stamp in (True, float("nan")):
            raw = live_feed.to_webull_raw({"symbol": "AAPL", "last": 1.0, "quote_time_ms": NOW_MS, "recv_ts_ms": stamp})
            self.assertNotIn("recv_ts_ms", raw)

    def test_schwab_stream_staleness_cools_schwab_down(self):
        resolver = data_source.Resolver(client_factory=lambda: SimpleNamespace(state=lambda: "ok"))
        data_source.set_resolver(resolver)
        self.addCleanup(data_source.set_resolver, None)
        client = SimpleNamespace(redact=lambda text: text)
        transport = schwab_stream.SchwabStreamTransport(client, clock=lambda: 100.0, stale_after=60.0)
        transport.ws = object()
        transport.last_frame_at = 0.0

        async def scenario():
            with self.assertRaises(webull.StreamUnavailable):
                await transport.receive(1.0)
        asyncio.run(scenario())
        self.assertEqual(resolver.cooldown()[0], "stale")
        self.assertEqual(resolver.schwab_blocker(), "stale")


class AuthorizeWakesFeedsTests(unittest.TestCase):
    def test_schwab_login_wakes_feed_backoff(self):
        async def finished(client, url, caller):
            return {"state": "ok"}

        async def scenario():
            events = [asyncio.Event() for _ in range(3)]
            return events
        loop = asyncio.new_event_loop()
        try:
            events = loop.run_until_complete(scenario())
        finally:
            loop.close()
        feed, quote, chart = (SimpleNamespace(retry_quote=e) for e in events)
        state = main.app.state
        missing = object()
        saved = {name: getattr(state, name, missing) for name in ("feed", "quote_feeds", "chart_feeds")}
        state.feed, state.quote_feeds, state.chart_feeds = feed, {"MSFT": quote}, {("NVDA", False): (chart, None)}
        try:
            with patch.object(option_routes.schwab_login, "finish", finished), \
                    patch.object(option_routes, "_schwab_owner"):
                status, _ = asgi("POST", "/api/schwab/authorize", {"redirect_url": "https://127.0.0.1:8182/?code=x"})
        finally:
            for name, value in saved.items():
                if value is missing:
                    delattr(state, name)
                else:
                    setattr(state, name, value)
        self.assertEqual(status, 200)
        self.assertTrue(all(e.is_set() for e in events))


if __name__ == "__main__":
    unittest.main()
