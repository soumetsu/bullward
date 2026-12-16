"""Deep history: normalization, sessions, SQLite cache (v5), missing-range fetching, cross-check and degrade.

No network: Schwab and Massive are served by httpx.MockTransport; each test uses a temporary SQLite database.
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

from backend import database, history, massive_data, schwab
from backend.database import BARS, migrate_database
from backend.massive_data import httpx


def ms(text):
    return int(datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp() * 1000)


NOW = ms("2026-12-16T20:00:00")
MIN = 60_000
ENV = {"SCHWAB_CLIENT_ID": "APPKEY-client-id-0123456789abcdef", "SCHWAB_CLIENT_SECRET": "APPSECRET-value-42",
       "MASSIVE_API_KEY": "MASSIVE-test-key-0123456789abcdef", "MASSIVE_HISTORY_DAYS": "", "MASSIVE_SAME_DAY": ""}


def price(ts):
    return 100 + (ts // MIN % 50) * 0.01


class Provider:
    """Deterministic fake bars for both providers. Overrides tweak single bars on one side."""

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


class MassiveFake(Provider):
    def __init__(self, *args, status=200, **kwargs):
        super().__init__(*args, **kwargs)
        self.status = status

    def __call__(self, request):
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={"status": "NOT_AUTHORIZED",
                                                     "message": "Your plan doesn't include this data timeframe."})
        parts = request.url.path.split("/")
        multiplier, span, start, end = int(parts[6]), parts[7], int(parts[8]), int(parts[9])
        step = {"minute": MIN, "hour": 60 * MIN, "day": history.DAY_MS}[span] * multiplier
        results = [{"t": ts, "o": v["open"], "h": v["high"], "l": v["low"], "c": v["close"], "v": v["volume"],
                    "vw": v["close"], "n": 10} for ts, v in self.bars(start, end, step)]
        return httpx.Response(200, json={"status": "OK", "results": results})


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

    def massive_client(self, fake):
        return massive_data.MassiveClient(transport=httpx.MockTransport(fake), sleep=self._no_sleep)

    @staticmethod
    async def _no_sleep(_seconds):
        return None

    def get(self, *args, schwab_fake=None, massive_fake=None, logged_in=True, **kwargs):
        s_client = self.schwab_client(schwab_fake or SchwabFake(), logged_in)
        m_client = self.massive_client(massive_fake or MassiveFake())

        async def go():
            try:
                return await history.get_history(*args, db_path=self.db, now=kwargs.pop("now", NOW),
                                                 schwab_client=s_client, massive_client=m_client, **kwargs)
            finally:
                await s_client.aclose()
                await m_client.aclose()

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

    def test_daily_key_aligns_both_providers_to_midnight_eastern(self):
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
    def test_schwab_and_massive_share_one_shape(self):
        ts = ms("2026-12-14T14:30:00")
        s = history.normalize_schwab("aapl", "1m", [{"datetime": ts, "open": 1, "high": 2, "low": 0.5, "close": 1.5,
                                                     "volume": 10}])
        m = history.normalize_massive("AAPL", "1m", [{"t": ts, "o": 1, "h": 2, "l": 0.5, "c": 1.5, "v": 10,
                                                      "vw": 1.2, "n": 3}])
        self.assertEqual(set(s[0]), set(m[0]))
        self.assertEqual((s[0]["symbol"], s[0]["source"], s[0]["session"], s[0]["adjusted"]),
                         ("AAPL", "schwab", "regular", True))
        self.assertEqual((m[0]["source"], m[0]["vwap"], m[0]["trades"]), ("massive", 1.2, 3))

    def test_schwab_hourly_is_aggregated_from_30_minute_bars(self):
        candles = [{"datetime": ms(t), "open": o, "high": o + 1, "low": o - 1, "close": o + 0.5, "volume": 100}
                   for t, o in (("2026-12-14T13:30:00", 10), ("2026-12-14T14:00:00", 11),
                                ("2026-12-14T14:30:00", 12), ("2026-12-14T15:00:00", 13))]
        bars = history.normalize_schwab("SPY", "1h", candles)
        self.assertEqual([b["ts_ms"] for b in bars], [ms("2026-12-14T13:00:00"), ms("2026-12-14T14:00:00"),
                                                      ms("2026-12-14T15:00:00")])
        mid = bars[1]
        self.assertEqual((mid["open"], mid["high"], mid["low"], mid["close"], mid["volume"]), (11, 13, 10, 12.5, 200))
        self.assertEqual(mid["interval"], "1h")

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
        self.assertEqual(history.read_bars(self.db, "AAPL", "1m", ts, ts + 10 * MIN, "massive"), [])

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
        self.assertEqual(auto["used_source"], "massive")
        self.assertEqual(auto["status"], "partial")
        self.assertEqual(len(auto["bars"]), 10)

    def test_massive_unconfigured_and_not_entitled(self):
        with patch.dict(os.environ, {"MASSIVE_API_KEY": ""}):
            result = self.get("AAPL", "1m", self.START, self.END, "massive")
        self.assertEqual(result["sources"]["massive"]["status"], "unconfigured")
        self.assertEqual(result["status"], "unavailable")

        both = self.get("AAPL", "1m", self.START, self.END, "both", massive_fake=MassiveFake(status=403))
        self.assertEqual(both["sources"]["massive"]["status"], "not_entitled")
        self.assertEqual(both["sources"]["schwab"]["status"], "ok")
        self.assertEqual(both["status"], "partial")
        self.assertEqual(both["used_source"], "schwab")
        self.assertEqual(history.read_coverage(self.db, "AAPL", "1m", "massive"), [])  # failures are not coverage

    def test_massive_plan_clamps_skip_the_network(self):
        fake = MassiveFake()
        old = self.get("AAPL", "1d", "2020-01-02", "2020-02-01", "massive", massive_fake=fake)
        self.assertEqual(fake.requests, [])
        self.assertEqual(old["sources"]["massive"]["status"], "not_entitled")
        today = MassiveFake()
        same_day = self.get("AAPL", "1m", "2026-12-16T14:30:00Z", "2026-12-16T14:40:00Z", "massive", massive_fake=today)
        self.assertEqual(today.requests, [])
        self.assertIn("plan", same_day["message"])
        with patch.dict(os.environ, {"MASSIVE_SAME_DAY": "1"}):
            lifted = MassiveFake()
            result = self.get("AAPL", "1m", "2026-12-16T14:30:00Z", "2026-12-16T14:40:00Z", "massive",
                              massive_fake=lifted)
        self.assertEqual(len(lifted.requests), 1)
        self.assertEqual(len(result["bars"]), 10)

    def test_auto_uses_massive_when_schwab_history_is_too_shallow(self):
        schwab_fake = SchwabFake(earliest=ms("2026-12-10T00:00:00"), daily_hour=6)
        massive_fake = MassiveFake(daily_hour=5)
        result = self.get("AAPL", "1d", "2026-11-02", "2026-12-14", "auto",
                          schwab_fake=schwab_fake, massive_fake=massive_fake)
        self.assertEqual(result["used_source"], "massive")
        self.assertIn("does not reach", result["message"])
        self.assertGreater(len(result["bars"]), len(result["bars_by_source"]["schwab"]))
        # Both providers' daily bars land on the same midnight-ET keys.
        s_keys = {b["ts_ms"] for b in result["bars_by_source"]["schwab"]}
        m_keys = {b["ts_ms"] for b in result["bars_by_source"]["massive"]}
        self.assertTrue(s_keys and s_keys <= m_keys)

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


class CrossCheckTests(HistoryCase):
    def test_compare_sources_reports_mismatches(self):
        base = ms("2026-12-14T14:30:00")
        p6 = price(base + 6 * MIN)
        schwab_fake = SchwabFake(overrides={base + 6 * MIN: {"close": p6 * 1.05, "high": p6 * 1.05}})  # spike
        massive_fake = MassiveFake(missing={base + 3 * MIN},
                                   overrides={base + 5 * MIN: {"close": price(base + 5 * MIN) * 1.005},
                                              base + 7 * MIN: {"volume": 3000}})
        s_client, m_client = self.schwab_client(schwab_fake), self.massive_client(massive_fake)

        async def go():
            try:
                return await history.compare_sources("AAPL", "1m", "2026-12-14T14:30:00Z", "2026-12-14T14:40:00Z",
                                                     db_path=self.db, now=NOW, schwab_client=s_client,
                                                     massive_client=m_client)
            finally:
                await s_client.aclose()
                await m_client.aclose()

        report = asyncio.run(go())
        c = report["counts"]
        self.assertEqual((c["schwab"], c["massive"], c["matched"]), (10, 9, 9))
        self.assertEqual((c["missing_in_massive"], c["missing_in_schwab"]), (1, 0))
        self.assertEqual(report["missing_in_massive"]["ts_ms"], [base + 3 * MIN])
        self.assertEqual(report["missing_in_massive"]["by_session"]["regular"], 1)
        self.assertEqual(c["ohlc_mismatch_bars"], 2)
        fields = {(m["ts_ms"], m["field"]) for m in report["ohlc_mismatches"]}
        self.assertIn((base + 5 * MIN, "close"), fields)
        self.assertIn((base + 6 * MIN, "high"), fields)
        self.assertEqual([v["ts_ms"] for v in report["volume"]["differences"]], [base + 7 * MIN])
        suspects = {(s["source"], s["ts_ms"]): s["reasons"] for s in report["suspect_bars"]}
        self.assertIn("isolated_spike", suspects[("schwab", base + 6 * MIN)])
        self.assertIn("large_disagreement", suspects[("massive", base + 6 * MIN)])
        self.assertEqual(report["verdict"], "disagree")
        self.assertIn("missing from Massive", report["summary"])
        self.assertIn("Verdict", report["summary"])
        self.assertEqual(report["sources"]["schwab"]["status"], "ok")

    def test_agreeing_sources_and_session_differences(self):
        schwab_bars = history.normalize_schwab("AAPL", "1m", [
            {"datetime": ms("2026-12-14T14:29:00") + i * MIN, "open": 10, "high": 10.1, "low": 9.9, "close": 10,
             "volume": 100} for i in range(3)])
        massive_bars = [dict(b, source="massive") for b in schwab_bars if b["session"] == "regular"]
        report = history.compare_bars([b for b in schwab_bars if b["session"] == "regular"], massive_bars, "1m")
        self.assertEqual(report["verdict"], "agree")
        self.assertIn("agree", report["summary"])
        mixed = history.compare_bars(schwab_bars, massive_bars, "1m")
        self.assertIn("only Schwab has pre bars", mixed["sessions"]["notes"])
        self.assertEqual(mixed["missing_in_massive"]["by_session"]["pre"], 1)

    def test_insufficient_data_and_bad_bars(self):
        report = history.compare_bars([], [], "1d")
        self.assertEqual(report["verdict"], "insufficient_data")
        bad = history.normalize_massive("AAPL", "1m", [{"t": ms("2026-12-14T14:30:00"), "o": 5, "h": 4, "l": 4.5,
                                                         "c": 6, "v": 0}])
        problems = history.bar_problems(bad, "1m")
        self.assertEqual(set(problems[bad[0]["ts_ms"]]), {"high_below_low", "open_outside_range",
                                                          "close_outside_range", "zero_volume_regular"})


if __name__ == "__main__":
    unittest.main()
