"""Numeric, replay and persistence checks for the chart indicators."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main

from backend.indicators import (
    IndicatorConfig, IndicatorRequest, IndicatorSettings, calculate_indicators,
    configurations, save_configuration, update_indicator_window,
)
from backend.observations import initialize_database


def bars(prices, start="2026-11-09T14:30:00+00:00"):
    opened = datetime.fromisoformat(start)
    return [
        dict(timestamp=(opened + timedelta(minutes=i)).astimezone(UTC).isoformat(),
             close=value, high=value, low=value, volume=1, ended=True)
        for i, value in enumerate(prices)
    ]


def calculate(rows, kind, length=None, interval="1m"):
    config = {"name": "Test", "id": 1, "type": kind, "settings": {"window": length} if length else {}}
    request = IndicatorRequest(short=2, long=3, candles=rows, interval=interval)
    return [item["points"] for item in calculate_indicators(request, [config])["series"][2:]]


class IndicatorTests(TestCase):
    def test_ema_seed_smoothing_and_forming(self):
        rows = bars([2, 4, 6, 1000, 4, 10])
        rows[3]["ended"] = False
        points, = calculate(rows, "ema", 3)
        self.assertEqual([p["value"] for p in points], [None, None, 4, None, 4, 7])

    def test_macd_warmup_signal_and_histogram(self):
        rows = bars([*range(1, 35), 45])
        line, signal, histogram = calculate(rows, "macd")
        for series, first in [(line, 25), (signal, 33), (histogram, 33)]:
            self.assertTrue(all(p["value"] is None for p in series[:first]))
        self.assertEqual([line[25]["value"], signal[33]["value"], histogram[33]["value"]], [7, 7, 0])
        delta = 10 * (2 / 13 - 2 / 27)
        for series, expected in zip([line, signal, histogram], [7 + delta, 7 + delta / 5, 4 * delta / 5]):
            self.assertAlmostEqual(series[-1]["value"], expected)

    def test_wilder_rsi(self):
        closes = [44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84,
                  46.08, 45.89, 46.03, 45.61, 46.28, 46.28, 46.00]
        series, = calculate(bars(closes), "rsi", 14)
        self.assertTrue(all(p["value"] is None for p in series[:14]))
        self.assertAlmostEqual(series[14]["value"], 70.4641, places=4)
        self.assertAlmostEqual(series[15]["value"], 66.2496, places=4)
        for prices, expected in [([1, 2, 3], 100), ([3, 2, 1], 0), ([2, 2, 2], 50)]:
            self.assertEqual(calculate(bars(prices), "rsi", 2)[0][-1]["value"], expected)

    def test_vwap_volume_coverage_and_session_reset(self):
        rows = bars([9, 12, 100, 6, 0, 50, 60])
        rows[0].update(high=15, volume=2)  # typical price 11
        rows[2]["volume"] = None
        rows[4]["volume"] = 0
        rows[5].update(observed_minutes=2, expected_minutes=5)
        rows[6]["ended"] = False
        rows.extend(bars([90, 99], "2026-11-10T14:30:00+00:00"))
        rows[-2]["volume"] = 0
        series, = calculate(rows, "vwap")
        self.assertEqual([p["value"] for p in series], [11, 34/3, None, 10, 10, None, None, None, 99])
        self.assertEqual([i for i, p in enumerate(series) if p.get("partial")], [3, 4])
        self.assertTrue(all(p["value"] is None for p in calculate(rows, "vwap", interval="1d")[0]))
        # The US summer open is 13:30 UTC; a late start and a missing bucket are explicit.
        summer = bars([10, 40, 20], "2026-07-02T13:30:00+00:00")
        self.assertTrue(calculate(summer[1:], "vwap")[0][0]["partial"])
        self.assertTrue(calculate(summer[::2], "vwap")[0][-1]["partial"])
        self.assertNotIn("partial", calculate(summer, "vwap")[0][0])
        self.assertIsNone(calculate(bars([20], "2026-11-27T18:00:00+00:00"), "vwap")[0][0]["value"])

    def test_replay_prefixes_and_forming_candles(self):
        rows = bars(range(1, 40))
        for kind, window in [("ema", 5), ("macd", None), ("rsi", 5), ("vwap", None)]:
            full = calculate(rows, kind, window)
            for stop in (3, 26, 35, 39):
                prefix = [*rows[:stop - 1], {**rows[stop - 1], "ended": False}]
                for series, reference in zip(calculate(prefix, kind, window), full, strict=True):
                    self.assertEqual(series[:-1], reference[:stop - 1])
                    self.assertIsNone(series[-1]["value"])

    def test_settings_round_trip(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "indicators.db"
            initialize_database(db)
            for kind in ("ema", "macd", "rsi", "vwap"):
                save_configuration(db, IndicatorConfig(name=kind.upper(), type=kind))
            items = configurations(db)
            self.assertEqual([i["settings"] for i in items], [{"window": 20}, {}, {"window": 14}, {}])
            self.assertEqual(update_indicator_window(db, items[0]["id"], IndicatorSettings(window=5))[0]["settings"],
                             {"window": 5})
            for kind in ("macd", "vwap"):
                item = next(i for i in items if i["type"] == kind)
                with self.assertRaisesRegex(ValueError, "fixed"):
                    update_indicator_window(db, item["id"], IndicatorSettings(window=7))
                with self.assertRaisesRegex(ValueError, "fixed"):
                    save_configuration(db, IndicatorConfig(name="Other", type=kind, settings={"window": 7}))


if __name__ == "__main__":
    main()
