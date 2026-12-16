"""Horizon presets, bar conversion, session-aligned hourly bars, folds and cache-only loading."""
import asyncio
from datetime import UTC, date, datetime, time as dtime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from backend import history, horizons
from backend.backtest import BacktestRequest, periods_per_year
from backend.database import migrate_database
from backend.horizons import HORIZONS, FoldSpec, to_engine_bars, walk_forward_folds
from backend.timeframes import EASTERN, session_bounds


def et_ms(day, hour, minute=0):
    return int(datetime.combine(day, dtime(hour, minute), EASTERN).timestamp() * 1000)


def hbar(ts, price=100.0, interval="30m", source="schwab", symbol="TST"):
    return {"symbol": symbol, "interval": interval, "ts_ms": ts, "open": price, "high": price + 1, "low": price - 1,
            "close": price + 0.5, "volume": 1000.0, "vwap": None, "trades": None,
            "session": history.session_of(ts, interval), "source": source, "adjusted": True}


def engine_days(count, start=date(2024, 1, 2), per_day=1, minutes=390):
    """Engine bars over real sessions: ``per_day`` bars of ``minutes`` from each session open."""
    out, day = [], start
    while len({b["timestamp"][:10] for b in out}) < count:
        bounds = session_bounds(day)
        day += timedelta(days=1)
        if not bounds:
            continue
        for k in range(per_day):
            moment = bounds[0] + timedelta(minutes=k * minutes)
            out.append({"timestamp": moment.strftime("%Y-%m-%dT%H:%M:%SZ"), "open": 100.0, "high": 101.0,
                        "low": 99.0, "close": 100.5, "volume": 10, "bid": None, "ask": None})
    return out


class PresetTests(unittest.TestCase):
    def test_horizon_intervals_and_session_handling(self):
        self.assertEqual(HORIZONS["scalp"].intervals, ("1m", "5m"))
        self.assertEqual(HORIZONS["intraday"].intervals, ("15m", "1h"))
        self.assertEqual(HORIZONS["swing"].intervals, ("1d",))
        self.assertTrue(HORIZONS["scalp"].flat_by_close and HORIZONS["intraday"].flat_by_close)
        self.assertFalse(HORIZONS["swing"].flat_by_close)
        self.assertTrue(HORIZONS["swing"].hold_overnight)

    def test_default_lookbacks_fit_inside_schwab_depth(self):
        for spec in HORIZONS.values():
            for interval in spec.intervals:
                source = horizons.SOURCE_INTERVAL[interval]
                with self.subTest(horizon=spec.name, interval=interval):
                    self.assertLess(spec.lookback_days[interval], history.SCHWAB_DEPTH_DAYS[source])
                    self.assertLessEqual(spec.lookback_days[interval], history.MAX_SPAN_DAYS[source])

    def test_scalp_delay_is_largest_relative_to_bar_length(self):
        ratios = {name: spec.exec_delay_ms / (horizons.INTERVAL_MINUTES[spec.intervals[0]] * 60_000)
                  for name, spec in HORIZONS.items()}
        self.assertEqual(max(ratios, key=ratios.get), "scalp")

    def test_annualization_per_interval(self):
        self.assertEqual(periods_per_year(1), 252 * 390)
        self.assertEqual(periods_per_year(5), 252 * 78)
        self.assertEqual(periods_per_year(15), 252 * 26)
        self.assertEqual(periods_per_year(60), 252 * 7)   # six full hours plus the 15:30-16:00 half hour
        self.assertEqual(periods_per_year(390), 252)
        self.assertEqual(HORIZONS["swing"].periods_per_year("1d"), 252)

    def test_horizon_request_presets(self):
        swing = horizons.horizon_request("spy", "swing", "1d")
        self.assertIsInstance(swing, BacktestRequest)
        self.assertEqual((swing.interval_minutes, swing.flatten_eod, swing.horizon), (390, False, "swing"))
        scalp = horizons.horizon_request("spy", "scalp", "5m")
        self.assertEqual((scalp.interval_minutes, scalp.flatten_eod, scalp.symbol), (5, True, "SPY"))
        self.assertEqual(horizons.horizon_request("spy", "intraday", "1h").interval_minutes, 60)
        with self.assertRaises(ValueError):
            horizons.horizon_request("spy", "swing", "5m")
        with self.assertRaises(ValueError):
            horizons.get_horizon("weekly")

    def test_catalog_is_serializable(self):
        import json
        catalog = horizons.horizon_catalog()
        self.assertEqual([h["name"] for h in catalog["horizons"]], ["scalp", "intraday", "swing"])
        self.assertEqual(catalog["universe"], ["SPY", "QQQ", "AAPL", "NVDA", "TSLA", "MSFT"])
        json.dumps(catalog)


class ConversionTests(unittest.TestCase):
    def test_daily_bars_are_stamped_at_the_session_open(self):
        day = date(2024, 7, 3)  # early close day still has a regular open
        bars = to_engine_bars([hbar(history._midnight_et_ms(day), interval="1d"),
                               hbar(history._midnight_et_ms(date(2024, 7, 4)), interval="1d")], "1d")
        self.assertEqual(len(bars), 1)  # July 4th is a holiday
        self.assertEqual(bars[0]["timestamp"], session_bounds(day)[0].strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual(set(bars[0]), {"timestamp", "open", "high", "low", "close", "volume", "bid", "ask"})

    def test_hourly_bars_align_to_the_open_and_keep_the_half_hour(self):
        day = date(2024, 3, 12)
        raw = [hbar(et_ms(day, 9, 0))]  # pre-market 30m bar: dropped
        raw += [hbar(et_ms(day, 9, 30) + k * 1_800_000, price=100 + k) for k in range(13)]
        bars = to_engine_bars(raw, "1h")
        opens = [datetime.fromisoformat(b["timestamp"].replace("Z", "+00:00")).astimezone(EASTERN).strftime("%H:%M")
                 for b in bars]
        self.assertEqual(opens, ["09:30", "10:30", "11:30", "12:30", "13:30", "14:30", "15:30"])
        first = bars[0]
        self.assertEqual((first["open"], first["close"]), (100, 101.5))
        self.assertEqual((first["high"], first["low"]), (102, 99))
        self.assertEqual(first["volume"], 2000.0)

    def test_incomplete_hour_is_dropped(self):
        day = date(2024, 3, 12)
        raw = [hbar(et_ms(day, 9, 30)), hbar(et_ms(day, 10, 0)), hbar(et_ms(day, 10, 30))]
        self.assertEqual(len(to_engine_bars(raw, "1h")), 1)

    def test_invalid_and_extended_bars_are_skipped(self):
        day = date(2024, 3, 12)
        bad = hbar(et_ms(day, 10, 0), interval="5m")
        bad["high"] = 50.0
        bars = to_engine_bars([hbar(et_ms(day, 9, 30), interval="5m"), bad, hbar(et_ms(day, 16, 0), interval="5m")],
                              "5m")
        self.assertEqual(len(bars), 1)


class FoldTests(unittest.TestCase):
    def test_rolling_folds_do_not_overlap_and_train_precedes_test(self):
        bars = engine_days(40, per_day=3, minutes=60)
        folds = walk_forward_folds(bars, FoldSpec(10, 5), max_folds=0)
        self.assertEqual(len(folds), 6)  # (40 - 10) // 5
        for fold in folds:
            self.assertEqual(fold["train"][1], fold["test"][0])
            self.assertLess(bars[fold["train"][1] - 1]["timestamp"], bars[fold["test"][0]]["timestamp"])
            self.assertEqual(fold["test"][1] - fold["test"][0], 15)
            self.assertEqual(fold["train"][1] - fold["train"][0], 30)
        for earlier, later in zip(folds, folds[1:]):
            self.assertLessEqual(earlier["test"][1], later["test"][0])  # tests never overlap
        self.assertEqual([f["fold"] for f in folds], [1, 2, 3, 4, 5, 6])

    def test_max_folds_keeps_the_most_recent(self):
        bars = engine_days(40)
        every = walk_forward_folds(bars, FoldSpec(10, 5), max_folds=0)
        recent = walk_forward_folds(bars, FoldSpec(10, 5), max_folds=2)
        self.assertEqual([f["test"] for f in recent], [f["test"] for f in every[-2:]])
        self.assertEqual(walk_forward_folds(bars[:14], FoldSpec(10, 5)), [])


class CacheLoadTests(unittest.TestCase):
    def setUp(self):
        self.dir = TemporaryDirectory()
        self.db = Path(self.dir.name) / "primary.sqlite3"
        migrate_database(self.db)

    def tearDown(self):
        self.dir.cleanup()

    def test_cache_only_load_never_calls_get_history_and_uses_one_source(self):
        day = date(2024, 3, 12)
        schwab = [hbar(et_ms(day, 9, 30) + k * 300_000, interval="5m") for k in range(78)]
        massive = [hbar(et_ms(day, 9, 30) + k * 300_000, price=200, interval="5m", source="massive") for k in range(5)]
        history.upsert_bars(self.db, schwab + massive)
        end = datetime(2024, 3, 13, tzinfo=UTC)
        with mock.patch.object(history, "get_history", side_effect=AssertionError("network path used")):
            result = asyncio.run(horizons.load_bars("tst", "scalp", "5m", end=end, db_path=self.db))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["source"], "schwab")
        self.assertEqual(len(result["bars"]), 78)
        self.assertTrue(all(b["open"] == 100.0 for b in result["bars"]))
        self.assertEqual(result["interval_minutes"], 5)

    def test_empty_cache_reports_how_to_fetch(self):
        result = asyncio.run(horizons.load_bars("TST", "swing", db_path=self.db,
                                                end=datetime(2024, 3, 13, tzinfo=UTC)))
        self.assertEqual((result["status"], result["bars"]), ("empty", []))
        self.assertIn("fetch", result["message"])

    def test_fetch_goes_through_get_history(self):
        day = date(2024, 3, 12)
        fake = {"bars": [hbar(history._midnight_et_ms(day), interval="1d")], "status": "ok", "message": "",
                "used_source": "schwab"}

        async def get_history(*args, **kwargs):
            self.assertEqual(args[1], "1d")
            return fake
        with mock.patch.object(history, "get_history", side_effect=get_history):
            result = asyncio.run(horizons.load_bars("TST", "swing", db_path=self.db, fetch=True,
                                                    end=datetime(2024, 3, 13, tzinfo=UTC)))
        self.assertEqual(len(result["bars"]), 1)

    def test_wrong_interval_for_horizon_is_rejected(self):
        with self.assertRaises(ValueError):
            asyncio.run(horizons.load_bars("TST", "swing", "5m", db_path=self.db))


if __name__ == "__main__":
    unittest.main()
