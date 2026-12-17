"""Deep history: normalization, sessions, SQLite cache (v5), missing-range fetching, validation and degrade.

Price history is Schwab only. No network: Schwab is served by httpx.MockTransport; each test uses a temporary
SQLite database.
"""
import asyncio
import os
import sqlite3
import time
import unittest
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx2 as httpx

from backend import database, history, schwab
from backend.database import BARS, migrate_database


def ms(text):
    return int(datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp() * 1000)


NOW = ms("2026-12-16T20:00:00")
MIN = 60_000
ENV = {"SCHWAB_CLIENT_ID": "APPKEY-client-id-0123456789abcdef", "SCHWAB_CLIENT_SECRET": "APPSECRET-value-42"}


def price(ts):
    return 100 + (ts // MIN % 50) * 0.01


class Provider:
    """Deterministic fake bars. Overrides tweak single bars; ``missing`` drops them."""

    def __init__(self, earliest=0, overrides=None, missing=(), step=MIN, daily_hour=None):
        self.earliest, self.overrides, self.missing = earliest, overrides or {}, set(missing)
        self.step, self.daily_hour = step, daily_hour
        self.requests = []

    def bars(self, start, end, step):
        out = []
        if step == history.DAY_MS:
            day = datetime.fromtimestamp(start / 1000, UTC).date()
            while True:
                ts = int(datetime(day.year, day.month, day.day, self.daily_hour, tzinfo=UTC).timestamp() * 1000)
                if ts > end:
                    break
                if ts >= max(start, self.earliest) and day.weekday() < 5:
                    out.append(self.bar(ts))
                day = date.fromordinal(day.toordinal() + 1)
            return out
        ts = -(-max(start, self.earliest) // step) * step
        while ts <= end:
            if ts not in self.missing:
                out.append(self.bar(ts))
            ts += step
        return out

    def bar(self, ts):
        p = price(ts)
        values = {"open": p, "high": p + 0.05, "low": p - 0.05, "close": p + 0.01, "volume": 1000}
        values.update(self.overrides.get(ts, {}))
        return ts, values


class SchwabFake(Provider):
    def __call__(self, request):
        self.requests.append(request)
        q = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        step = history.DAY_MS if q["frequencyType"] == "daily" else int(q["frequency"]) * MIN
        candles = [{"datetime": ts, **v} for ts, v in self.bars(int(q["startDate"]), int(q["endDate"]), step)]
        return httpx.Response(200, json={"symbol": q["symbol"], "empty": not candles, "candles": candles})


class HistoryCase(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, ENV)
        self.env.start()
        self.dir = TemporaryDirectory()
        self.db = Path(self.dir.name) / "primary.sqlite3"
        migrate_database(self.db)
        self.token = Path(self.dir.name) / "schwab-token.json"

    def tearDown(self):
        self.env.stop()
        self.dir.cleanup()

    def schwab_client(self, fake, logged_in=True):
        if logged_in:
            now = time.time()
            schwab.write_token_file(self.token, {
                "access_token": "ACCESS-token-value-abcdefghijklmnop", "refresh_token": "REFRESH-token-value-qrst",
                "access_expires_at": now + 1500, "refresh_issued_at": now,
                "refresh_expires_at": now + 6 * 86400})
        return schwab.SchwabClient(transport=httpx.MockTransport(fake), path=self.token)

    def get(self, *args, schwab_fake=None, logged_in=True, **kwargs):
        s_client = self.schwab_client(schwab_fake or SchwabFake(), logged_in)

        async def go():
            try:
                return await history.get_history(*args, db_path=self.db, now=kwargs.pop("now", NOW),
                                                 schwab_client=s_client, **kwargs)
            finally:
                await s_client.aclose()

        return asyncio.run(go())


class TimeAndSessionTests(unittest.TestCase):
    def test_sessions(self):
        cases = [("2026-12-14T14:30:00", "1m", "regular"), ("2026-12-14T14:29:00", "1m", "pre"),
                 ("2026-12-14T09:00:00", "1m", "pre"), ("2026-12-14T21:00:00", "1m", "post"),
                 ("2026-12-15T02:00:00", "1m", "overnight"), ("2026-12-12T15:00:00", "1m", "overnight"),
                 ("2026-11-27T18:30:00", "1m", "post"),        # Black Friday early close at 13:00 ET
                 ("2026-12-14T14:00:00", "1h", "regular"),     # 09:00-10:00 ET hour overlaps the open
                 ("2026-12-14T21:00:00", "1h", "post"), ("2026-12-14T05:00:00", "1d", "regular")]
        for text, interval, expected in cases:
            with self.subTest(text=text, interval=interval):
                self.assertEqual(history.session_of(ms(text), interval), expected)

    def test_daily_key_aligns_provider_stamps_to_midnight_eastern(self):
        midnight = ms("2026-12-15T05:00:00")
        for provider_ts in (ms("2026-12-15T06:00:00"), ms("2026-12-15T05:00:00"), ms("2026-12-15T02:00:00")):
            self.assertEqual(history.daily_key(provider_ts), midnight)
        self.assertEqual(history.daily_key(ms("2026-07-01T05:00:00")), ms("2026-07-01T04:00:00"))  # CDT -> EDT

    def test_to_ms_and_date_bounds(self):
        self.assertEqual(history.to_ms(date(2026, 12, 14)), ms("2026-12-14T05:00:00"))
        self.assertEqual(history.to_ms(date(2026, 12, 14), end=True), ms("2026-12-15T05:00:00"))
        self.assertEqual(history.to_ms("2026-12-14T14:30:00Z"), ms("2026-12-14T14:30:00"))
        self.assertEqual(history.to_ms(ms("2026-12-14T14:30:00")), ms("2026-12-14T14:30:00"))
        for bad in (True, 12345, "yesterday", object()):
            with self.assertRaises(history.HistoryError):
                history.to_ms(bad)

    def test_completion_cutoff(self):
        self.assertEqual(history.completion_cutoff("1m", ms("2026-12-14T14:35:30")), ms("2026-12-14T14:33:00"))
        self.assertEqual(history.completion_cutoff("1d", ms("2026-12-14T18:00:00")), ms("2026-12-14T05:00:00"))
        self.assertEqual(history.completion_cutoff("1d", ms("2026-12-15T01:00:00")), ms("2026-12-15T05:00:00"))

    def test_subtract_ranges(self):
        self.assertEqual(history.subtract_ranges(0, 100, []), [(0, 100)])
        self.assertEqual(history.subtract_ranges(0, 100, [(10, 20), (15, 30), (50, 60)]), [(0, 10), (30, 50), (60, 100)])
        self.assertEqual(history.subtract_ranges(0, 100, [(-5, 200)]), [])
        self.assertEqual(history.subtract_ranges(40, 60, [(0, 45), (55, 80)]), [(45, 55)])


class NormalizationTests(unittest.TestCase):
    def test_schwab_bar_shape(self):
        ts = ms("2026-12-14T14:30:00")
        s = history.normalize_schwab("aapl", "1m", [{"datetime": ts, "open": 1, "high": 2, "low": 0.5, "close": 1.5,
                                                     "volume": 10}])
        self.assertEqual(set(s[0]), {"symbol", "interval", "ts_ms", "open", "high", "low", "close", "volume", "vwap",
                                     "trades", "session", "source", "adjusted"})
        self.assertEqual((s[0]["symbol"], s[0]["source"], s[0]["session"], s[0]["adjusted"]),
                         ("AAPL", "schwab", "regular", True))

    def test_massive_is_not_a_price_source(self):
        self.assertEqual(history.SOURCES, ("schwab",))
        self.assertNotIn("massive", history.SOURCE_CHOICES)
        self.assertFalse(hasattr(history, "normalize_massive") or hasattr(history, "fetch_massive"))
        with self.assertRaises(history.HistoryError):
            history._validate("AAPL", "1d", "2026-12-14", "2026-12-14", "massive")
        with self.assertRaises(history.HistoryError):
            history._validate("AAPL", "1d", "2026-12-14", "2026-12-14", "both")

    def test_schwab_hourly_is_aggregated_from_30_minute_bars(self):
        candles = [{"datetime": ms(t), "open": o, "high": o + 1, "low": o - 1, "close": o + 0.5, "volume": 100}
                   for t, o in (("2026-12-14T13:30:00", 10), ("2026-12-14T14:00:00", 11),
                                ("2026-12-14T14:30:00", 12), ("2026-12-14T15:00:00", 13))]
        bars = history.normalize_schwab("SPY", "1h", candles)
        # Session-anchored (09:30-10:30 ET), regular session only: the pre-market 08:30 and 09:00 bars are not used.
        self.assertEqual([b["ts_ms"] for b in bars], [ms("2026-12-14T14:30:00")])
        hour = bars[0]
        self.assertEqual((hour["open"], hour["high"], hour["low"], hour["close"], hour["volume"]),
                         (12, 14, 11, 13.5, 200))
        self.assertEqual((hour["interval"], hour["session"]), ("1h", "regular"))

    def test_schwab_price_history_validation(self):
        candles = schwab.normalize_price_history([
            {"datetime": 2000, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 5},
            {"datetime": 1000, "open": 1, "high": 1, "low": 1, "close": 1, "volume": -1},
            {"datetime": 3000, "open": "NaN", "high": 1, "low": 1, "close": 1},
            {"datetime": None, "open": 1, "high": 1, "low": 1, "close": 1}, "junk"])
        self.assertEqual([c["datetime"] for c in candles], [1000, 2000])
        self.assertEqual(candles[0]["volume"], 0)


class CacheTests(HistoryCase):
    def test_migration_from_v4_adds_history_tables_and_keeps_rows(self):
        path = Path(self.dir.name) / "old.sqlite3"
        bars_path = Path(self.dir.name) / "old-bars.sqlite3"
        with patch.object(database, "SCHEMA_VERSION", 4):
            migrate_database(path)
            migrate_database(bars_path, BARS)
        with closing(sqlite3.connect(path)) as connection, connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 4)
            connection.execute("INSERT INTO paper_risk VALUES ('live', 'balanced')")
            self.assertIsNone(connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='history_bars'").fetchone())
        migrate_database(path)
        migrate_database(bars_path, BARS)
        with closing(sqlite3.connect(path)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], database.SCHEMA_VERSION)
            self.assertEqual(connection.execute("SELECT version FROM schema_metadata").fetchone()[0], database.SCHEMA_VERSION)
            names = {r[0] for r in connection.execute("SELECT name FROM sqlite_master")}
            self.assertTrue({"history_bars", "history_coverage", "history_bars_source_time"} <= names)
            self.assertEqual(connection.execute("SELECT level FROM paper_risk").fetchone()[0], "balanced")
            plan = " ".join(str(r) for r in connection.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM history_bars WHERE symbol='A' AND interval='1m' AND source='schwab' "
                "AND ts_ms >= 1 AND ts_ms < 2"))
            self.assertIn("USING", plan)  # indexed, never a full scan
        with closing(sqlite3.connect(bars_path)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], database.SCHEMA_VERSION)
            self.assertIsNone(connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='history_bars'").fetchone())

    def test_upsert_is_idempotent_and_updates(self):
        ts = ms("2026-12-14T14:30:00")
        bars = history.normalize_schwab("AAPL", "1m", [{"datetime": ts + i * MIN, "open": 1, "high": 2, "low": 0.5,
                                                         "close": 1.5, "volume": 10} for i in range(3)])
        history.upsert_bars(self.db, bars)
        history.upsert_bars(self.db, bars)
        changed = [dict(bars[0], close=1.75)]
        history.upsert_bars(self.db, changed)
        rows = history.read_bars(self.db, "AAPL", "1m", ts, ts + 10 * MIN, "schwab")
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["close"], 1.75)
        # Legacy rows from another source (the v5 table still allows 'massive') are never read as Schwab bars.
        history.upsert_bars(self.db, [dict(bars[1], source="massive", close=9.0)])
        self.assertEqual([r["close"] for r in history.read_bars(self.db, "AAPL", "1m", ts, ts + 10 * MIN, "schwab")],
                         [1.75, 1.5, 1.5])

    def test_coverage_merges_overlapping_ranges(self):
        for lo, hi in ((0, 10), (20, 30), (5, 22)):
            history.store_fetch(self.db, "AAPL", "1m", "schwab", [], (ms("2026-12-14T00:00:00") + lo * MIN,
                                                                     ms("2026-12-14T00:00:00") + hi * MIN), NOW)
        coverage = history.read_coverage(self.db, "AAPL", "1m", "schwab")
        self.assertEqual(len(coverage), 1)
        self.assertEqual(coverage[0][1] - coverage[0][0], 30 * MIN)


class GetHistoryTests(HistoryCase):
    START, END = "2026-12-14T14:30:00Z", "2026-12-14T14:40:00Z"

    def test_fetches_only_missing_ranges(self):
        fake = SchwabFake()
        first = self.get("AAPL", "1m", self.START, self.END, "schwab", schwab_fake=fake)
        self.assertEqual(first["status"], "ok")
        self.assertEqual(len(first["bars"]), 10)
        self.assertEqual(first["sources"]["schwab"]["status"], "ok")
        self.assertEqual(len(fake.requests), 1)
        q = parse_qs(fake.requests[0].url.query.decode())
        self.assertEqual((q["frequencyType"], q["frequency"], q["needExtendedHoursData"]), (["minute"], ["1"], ["true"]))

        again = SchwabFake()
        second = self.get("AAPL", "1m", self.START, self.END, "schwab", schwab_fake=again)
        self.assertEqual(again.requests, [])
        self.assertEqual(second["sources"]["schwab"]["status"], "cached")
        self.assertEqual(second["bars"], first["bars"])

        tail = SchwabFake()
        third = self.get("AAPL", "1m", self.START, "2026-12-14T14:50:00Z", "schwab", schwab_fake=tail)
        self.assertEqual(len(tail.requests), 1)
        self.assertEqual(parse_qs(tail.requests[0].url.query.decode())["startDate"], [str(ms("2026-12-14T14:40:00"))])
        self.assertEqual(len(third["bars"]), 20)

    def test_forming_bar_is_never_cached(self):
        now = ms("2026-12-14T14:35:30")
        result = self.get("AAPL", "1m", self.START, self.END, "schwab", now=now)
        self.assertEqual([b["ts_ms"] for b in result["bars"]], [ms("2026-12-14T14:30:00") + i * MIN for i in range(3)])
        self.assertEqual(history.read_coverage(self.db, "AAPL", "1m", "schwab"),
                         [(ms("2026-12-14T14:30:00"), ms("2026-12-14T14:33:00"))])

    def test_extended_flag_filters_sessions(self):
        regular = self.get("AAPL", "1m", "2026-12-14T14:25:00Z", self.END, "schwab")
        extended = self.get("AAPL", "1m", "2026-12-14T14:25:00Z", self.END, "schwab", extended=True)
        self.assertEqual(len(regular["bars"]), 10)
        self.assertEqual(len(extended["bars"]), 15)
        self.assertEqual({b["session"] for b in extended["bars"]}, {"pre", "regular"})

    def test_unauthorized_schwab_degrades_without_network(self):
        fake = SchwabFake()
        result = self.get("AAPL", "1m", self.START, self.END, "schwab", schwab_fake=fake, logged_in=False)
        self.assertEqual(fake.requests, [])
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["sources"]["schwab"]["status"], "unauthorized")
        self.assertEqual(result["bars"], [])
        self.assertIn("login", result["message"].lower())

        auto = self.get("AAPL", "1m", self.START, self.END, "auto", logged_in=False)
        self.assertIsNone(auto["used_source"])          # no fallback provider: Schwab only
        self.assertEqual(auto["status"], "unavailable")
        self.assertEqual(set(auto["sources"]), {"schwab"})

    def test_cached_bars_are_served_when_schwab_is_logged_out(self):
        first = self.get("AAPL", "1m", self.START, self.END, "schwab")
        self.token.unlink()                                        # logged out after the first fetch
        later = self.get("AAPL", "1m", self.START, "2026-12-14T14:50:00Z", "schwab", logged_in=False)
        self.assertEqual(later["status"], "partial")
        self.assertEqual(later["used_source"], "schwab")
        self.assertEqual(later["bars"], first["bars"])

    def test_twelve_year_daily_window_is_one_schwab_request(self):
        fake = SchwabFake(daily_hour=6)
        result = self.get("AAPL", "1d", "2014-10-01", "2026-12-14", "schwab", schwab_fake=fake)
        self.assertEqual(len(fake.requests), 1)
        q = parse_qs(fake.requests[0].url.query.decode())
        self.assertEqual((q["frequencyType"], q["periodType"]), (["daily"], ["year"]))
        self.assertEqual(q["startDate"], [str(history.to_ms("2014-10-01"))])
        self.assertGreater(len(result["bars"]), 3000)   # weekdays across about 12 years
        self.assertEqual(result["bars"][0]["ts_ms"], history.to_ms("2014-10-01"))

    def test_concurrent_identical_requests_coalesce(self):
        fake = SchwabFake()
        s_client = self.schwab_client(fake)

        async def go():
            try:
                return await asyncio.gather(*(history.get_history("AAPL", "1m", self.START, self.END, "schwab",
                                                                  db_path=self.db, now=NOW, schwab_client=s_client)
                                              for _ in range(3)))
            finally:
                await s_client.aclose()

        results = asyncio.run(go())
        self.assertEqual(len(fake.requests), 1)
        self.assertTrue(all(len(r["bars"]) == 10 for r in results))

    def test_invalid_input(self):
        for args in (("", "1m", self.START, self.END), ("AAPL", "2m", self.START, self.END),
                     ("AAPL", "1m", self.END, self.START), ("AAPL", "1m", "2020-01-01", "2026-01-01"),
                     ("AAPL", "1m", self.START, self.END, "yahoo")):
            with self.subTest(args=args), self.assertRaises(history.HistoryError):
                self.get(*args)


def minute_bars(start, count, **overrides):
    candles = []
    for i in range(count):
        ts = ms(start) + i * MIN
        values = {"datetime": ts, "open": 10, "high": 10.1, "low": 9.9, "close": 10, "volume": 100}
        values.update(overrides.get(i, {}))
        candles.append(values)
    return history.normalize_schwab("AAPL", "1m", candles)


def schwab_30m(day_open, day_close, overrides=None):
    """Shared 30m Schwab bars covering one regular session [open, close) given as ISO UTC strings."""
    candles, ts = [], ms(day_open)
    while ts < ms(day_close):
        values = {"datetime": ts, "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.1, "volume": 500}
        values.update((overrides or {}).get(ts, {}))
        candles.append(values)
        ts += 30 * MIN
    return history.normalize_schwab("AAPL", "30m", candles)


class SessionHourTests(unittest.TestCase):
    """Review fix 1: history's 1h bars are the session-anchored hours the backtest builds from 30m bars."""

    def test_full_day_and_half_day_hours(self):
        full = history.session_hours(schwab_30m("2026-12-14T14:30:00", "2026-12-14T21:00:00"))
        self.assertEqual([history._fmt_ts(b["ts_ms"], "1h")[-8:] for b in full],
                         ["09:30 ET", "10:30 ET", "11:30 ET", "12:30 ET", "13:30 ET", "14:30 ET", "15:30 ET"])
        self.assertEqual(full[-1]["volume"], 500)                   # 15:30-16:00 is clipped at the close
        half = history.session_hours(schwab_30m("2026-11-27T14:30:00", "2026-11-27T18:00:00"))
        self.assertEqual(len(half), 4)                               # Black Friday: 09:30 ... 12:30-13:00

    def test_incomplete_hour_is_dropped(self):
        bars = [b for b in schwab_30m("2026-12-14T14:30:00", "2026-12-14T21:00:00")
                if b["ts_ms"] != ms("2026-12-14T15:00:00")]
        hours = history.session_hours(bars)
        self.assertNotIn(ms("2026-12-14T14:30:00"), {b["ts_ms"] for b in hours})
        self.assertEqual(len(hours), 6)

    def test_matches_the_backtest_hourly_bars(self):
        from backend import horizons
        bars = schwab_30m("2026-12-14T14:30:00", "2026-12-14T21:00:00",
                          {ms("2026-12-14T16:00:00"): {"high": 11.0, "close": 10.9}})
        mine = history.session_hours(bars)
        theirs = horizons.to_engine_bars(bars, "1h")
        self.assertEqual([history.to_ms(b["timestamp"]) for b in theirs], [b["ts_ms"] for b in mine])
        for a, b in zip(mine, theirs):
            self.assertEqual((a["open"], a["high"], a["low"], a["close"]), (b["open"], b["high"], b["low"], b["close"]))


class FullCoverageTests(HistoryCase):
    """Review fix 1: a clean full day and a clean half day report full coverage for every interval."""

    def check(self, interval, day):
        fake = SchwabFake(daily_hour=6)
        client = self.schwab_client(fake)

        async def go():
            try:
                return await history.check_history("AAPL", interval, day, day, db_path=self.db, now=NOW,
                                                   schwab_client=client)
            finally:
                await client.aclose()

        return asyncio.run(go())

    def test_every_interval_full_and_half_day(self):
        expected = {"1m": (390, 210), "5m": (78, 42), "15m": (26, 14), "30m": (13, 7), "1h": (7, 4), "1d": (1, 1)}
        for interval, counts in expected.items():
            for day, count in zip(("2026-12-14", "2026-11-27"), counts):
                with self.subTest(interval=interval, day=day):
                    report = self.check(interval, day)
                    self.assertEqual(report["counts"]["expected"], count)
                    self.assertEqual(report["counts"]["missing"], 0)
                    self.assertEqual(report["counts"]["off_calendar"], 0)
                    self.assertEqual(report["coverage_pct"], 100.0)
                    self.assertEqual(report["verdict"], "clean", report["summary"])

    def test_one_hour_cache_only_check_uses_30m(self):
        self.check("30m", "2026-12-14")                              # fills the 30m cache

        async def cached():
            return await history.check_history("AAPL", "1h", "2026-12-14", "2026-12-14", db_path=self.db,
                                               now=NOW, fetch=False)

        report = asyncio.run(cached())
        self.assertEqual((report["counts"]["bars"], report["coverage_pct"], report["verdict"]), (7, 100.0, "clean"))

    def test_legacy_clock_aligned_hour_rows_are_ignored(self):
        legacy = history._bar("AAPL", "1h", ms("2026-12-14T15:00:00"), 10, 11, 9, 10, 100, "schwab", True)
        history.upsert_bars(self.db, [legacy])
        report = self.check("1h", "2026-12-14")
        self.assertEqual((report["counts"]["bars"], report["counts"]["off_calendar"]), (7, 0))


class NonFiniteAndDeadCodeTests(unittest.TestCase):
    def test_nonfinite_values_are_hard_problems(self):
        bars = minute_bars("2026-12-14T14:30:00", 5)
        bars[1] = dict(bars[1], high=float("inf"))
        bars[3] = dict(bars[3], volume=float("nan"))
        problems = history.bar_problems(bars, "1m")
        self.assertEqual(problems[bars[1]["ts_ms"]], ["nonfinite_value"])
        self.assertEqual(problems[bars[3]["ts_ms"]], ["nonfinite_value"])
        report = history.validate_bars(bars, "1m", ms("2026-12-14T14:30:00"), ms("2026-12-14T14:35:00"))
        self.assertEqual(report["verdict"], "problems")

    def test_massive_leftovers_are_gone(self):
        import inspect
        self.assertNotIn("not_entitled", inspect.getsource(history._ensure_source))
        self.assertNotIn("not_entitled", history.DEGRADED)
        self.assertFalse(hasattr(history, "aggregate"))             # the clock-aligned hourly roll-up is gone


class ValidationTests(HistoryCase):
    """Intra-source validation that replaced the Schwab-vs-Massive cross-check."""

    def test_clean_regular_session(self):
        bars = minute_bars("2026-12-14T14:30:00", 10)
        report = history.validate_bars(bars, "1m", ms("2026-12-14T14:30:00"), ms("2026-12-14T14:40:00"))
        self.assertEqual(report["verdict"], "clean")
        self.assertEqual(report["counts"]["expected"], 10)
        self.assertEqual(report["coverage_pct"], 100.0)
        self.assertIn("Verdict: clean", report["summary"])

    def test_duplicates_bad_ohlc_and_spike(self):
        bars = minute_bars("2026-12-14T14:30:00", 10, **{"4": {}})
        bars[6] = dict(bars[6], close=10.6, high=10.6)               # isolated spike (> 2% on 1m)
        bars[2] = dict(bars[2], open=12.0)                           # open above the high
        bars.append(dict(bars[3]))                                   # duplicate timestamp
        report = history.validate_bars(bars, "1m", ms("2026-12-14T14:30:00"), ms("2026-12-14T14:40:00"))
        self.assertEqual(report["verdict"], "problems")
        self.assertEqual(report["counts"]["duplicates"], 1)
        self.assertEqual(report["duplicates"][0]["ts_ms"], bars[3]["ts_ms"])
        reasons = {s["ts_ms"]: s["reasons"] for s in report["suspect_bars"]}
        self.assertIn("open_outside_range", reasons[bars[2]["ts_ms"]])
        self.assertIn("isolated_spike", reasons[bars[6]["ts_ms"]])
        self.assertIn("more than once", report["summary"])

    def test_gaps_against_the_exchange_calendar(self):
        bars = [b for i, b in enumerate(minute_bars("2026-12-14T14:30:00", 10)) if i != 3]
        report = history.validate_bars(bars, "1m", ms("2026-12-14T14:30:00"), ms("2026-12-14T14:40:00"))
        self.assertEqual(report["counts"]["missing"], 1)
        self.assertEqual(report["missing"]["ts_ms"], [ms("2026-12-14T14:33:00")])
        self.assertEqual(report["verdict"], "problems")              # 90% coverage is below the 95% floor
        # Daily: Christmas and weekends are not expected; a missing trading day is.
        days = [d for d in ("2026-12-21", "2026-12-22", "2026-12-24", "2026-12-28", "2026-12-29")]
        daily = [dict(history._bar("AAPL", "1d", history.to_ms(d), 10, 11, 9, 10, 1000, "schwab", True)) for d in days]
        report = history.validate_bars(daily, "1d", history.to_ms("2026-12-21"), history.to_ms("2026-12-29", end=True))
        self.assertEqual(report["counts"]["expected"], 6)             # 21, 22, 23, 24, 28, 29 (25th closed)
        self.assertEqual(report["missing"]["times"], ["2026-12-23"])
        self.assertEqual(report["counts"]["off_calendar"], 0)
        weekend = daily + [history._bar("AAPL", "1d", history.to_ms("2026-12-26"), 10, 11, 9, 10, 1000, "schwab", True)]
        report = history.validate_bars(weekend, "1d", history.to_ms("2026-12-21"), history.to_ms("2026-12-29", end=True))
        self.assertEqual(report["off_calendar"], ["2026-12-26"])

    def test_early_close_expects_fewer_bars(self):
        expected = history.expected_regular_starts("30m", ms("2026-11-27T05:00:00"), ms("2026-11-28T05:00:00"))
        self.assertEqual(len(expected), 7)                            # 09:30-13:00 ET on Black Friday

    def test_insufficient_data_and_bad_bars(self):
        report = history.validate_bars([], "1d")
        self.assertEqual(report["verdict"], "insufficient_data")
        bad = history.normalize_schwab("AAPL", "1m", [{"datetime": ms("2026-12-14T14:30:00"), "open": 5, "high": 4,
                                                       "low": 4.5, "close": 6, "volume": 0}])
        problems = history.bar_problems(bad, "1m")
        self.assertEqual(set(problems[bad[0]["ts_ms"]]), {"high_below_low", "open_outside_range",
                                                          "close_outside_range", "zero_volume_regular"})

    def test_check_history_fetches_then_validates(self):
        fake = SchwabFake(missing={ms("2026-12-14T14:33:00")})
        client = self.schwab_client(fake)

        async def go():
            try:
                return await history.check_history("AAPL", "1m", "2026-12-14T14:30:00Z", "2026-12-14T14:40:00Z",
                                                   db_path=self.db, now=NOW, schwab_client=client)
            finally:
                await client.aclose()

        report = asyncio.run(go())
        self.assertEqual(report["source"]["status"], "ok")
        self.assertEqual(report["counts"]["missing"], 1)
        self.assertTrue(report["summary"].startswith("AAPL 1m 2026-12-14"))
        self.assertIn("Schwab", report["summary"])


if __name__ == "__main__":
    unittest.main()
