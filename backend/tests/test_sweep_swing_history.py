"""Swing history: about 10 years of strictly out-of-sample daily folds, honest trade accounting, Schwab-depth
lookback limits, data-depth notes, and the rsi_reversion family (deterministic, causal). Offline."""
import asyncio
import io
from contextlib import redirect_stderr
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from backend import horizons, sweep
from backend.backtest import clamp_settings, signal_series
from backend.database import migrate_database
from backend.horizons import HORIZONS, FoldSpec, walk_forward_folds
from backend.indicators import evaluate_signal
from backend.scorecard import DEFAULT_GATE
from backend.tests.test_sweep import daily, store_daily

SWING = HORIZONS["swing"]
# About 12 years of sessions ending 2026-12-15: 504 train sessions then about 10 years of tests.
TWELVE_YEARS = daily(3_030, True, start=date(2014, 11, 3))


def parse(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


class FoldCoverageTests(unittest.TestCase):
    def test_default_swing_window_and_fold_limit(self):
        self.assertEqual(SWING.lookback_days["1d"], horizons.SWING_LOOKBACK_DAYS)
        self.assertGreaterEqual(SWING.lookback_days["1d"], 4_300)          # 12 years incl. the training span
        self.assertEqual(SWING.fold_limit("1d"), 40)
        self.assertEqual(HORIZONS["scalp"].fold_limit("5m"), 20)
        self.assertEqual(HORIZONS["intraday"].fold_limit("15m"), horizons.MAX_FOLDS)
        start, end = horizons.default_window(SWING, "1d", end=datetime(2026, 12, 16, tzinfo=UTC))
        self.assertGreater((end - start).days / 365.25, 12.0)

    def test_ten_years_of_strictly_out_of_sample_folds(self):
        bars = TWELVE_YEARS
        spec = SWING.folds["1d"]
        folds = walk_forward_folds(bars, spec, max_folds=SWING.fold_limit("1d"))
        sessions = len(horizons.session_groups(bars))
        self.assertEqual(sessions, 3_030)
        self.assertEqual(len(folds), (sessions - spec.train_sessions) // spec.test_sessions)   # 20
        self.assertEqual(len(folds), 20)
        self.assertEqual(folds[-1]["test"][1], len(bars))                   # newest session is tested
        for fold in folds:
            self.assertEqual(fold["train"][1], fold["test"][0])             # train ends where test starts
            self.assertLess(parse(fold["train_end"]), parse(fold["test_start"]))
            self.assertEqual(fold["test"][1] - fold["test"][0], spec.test_sessions)
            self.assertEqual(fold["train"][1] - fold["train"][0], spec.train_sessions)
        for before, after in zip(folds, folds[1:]):
            self.assertEqual(before["test"][1], after["test"][0])           # contiguous, never overlapping
        oos_years = (parse(folds[-1]["test_end"]) - parse(folds[0]["test_start"])).days / 365.25
        self.assertGreater(oos_years, 9.8)
        # The old limit of 12 folds would have tested only the last ~6 years.
        old = walk_forward_folds(bars, spec, max_folds=12)
        self.assertEqual(old[-1]["test"], folds[-1]["test"])
        self.assertLess((parse(old[-1]["test_end"]) - parse(old[0]["test_start"])).days / 365.25, 6.1)

    def test_end_anchored_folds_leave_leftover_sessions_at_the_start(self):
        bars = daily(700, True)
        folds = walk_forward_folds(bars, FoldSpec(120, 60), max_folds=0)
        groups = horizons.session_groups(bars)
        self.assertEqual(len(folds), (700 - 120) // 60)
        self.assertEqual(folds[0]["train"][0], groups[(700 - 180) % 60][0])
        self.assertEqual(folds[-1]["test"][1], len(bars))

    def test_trade_accounting_over_ten_years(self):
        result = sweep.evaluate_series("TST", "swing", "1d", TWELVE_YEARS, families=("ema_cross",),
                                       max_exit_profiles=1)[0]
        card, detail = result["scorecard"], result["detail"]
        folds = detail["folds"]
        self.assertEqual(len(folds), 20)
        self.assertEqual(card["metrics"]["folds_total"], 20)
        self.assertEqual(sum(f["test_trades"] for f in folds), card["metrics"]["trades"])
        self.assertAlmostEqual(sum(f["test_net_pnl"] for f in folds), card["metrics"]["net_pnl"], places=3)
        self.assertEqual(card["metrics"]["folds_positive"], sum(1 for f in folds if f["test_net_pnl"] > 0))
        self.assertEqual(card["period"]["start"], folds[0]["test_start"])
        self.assertEqual(card["period"]["end"], folds[-1]["test_end"])
        depth = card["data_depth"]
        self.assertEqual((depth["folds"], depth["folds_possible"], depth["oos_sessions"]), (20, 20, 2_520))
        self.assertGreater(depth["oos_years"], 9.8)
        self.assertFalse(depth["provider_limited"])                       # Schwab daily goes back decades
        self.assertEqual(card["cost_profile"]["source"], "default")


class DepthTests(unittest.TestCase):
    def test_lookbacks_never_exceed_schwab_depth(self):
        for spec in HORIZONS.values():
            for interval in spec.intervals:
                with self.subTest(horizon=spec.name, interval=interval):
                    self.assertLessEqual(spec.lookback_days[interval], horizons.max_lookback_days(interval))
        self.assertEqual(horizons.validate_lookback("1d", 5_500), 5_500)
        for interval, days in (("1m", 46), ("5m", 300), ("1h", 300), ("1d", 20_000), ("1d", 0)):
            with self.subTest(interval=interval, days=days), self.assertRaises(ValueError):
                horizons.validate_lookback(interval, days)
        with self.assertRaises(ValueError):
            horizons.default_window(HORIZONS["scalp"], "1m", lookback_days=90)

    def test_depth_note_blames_data_not_strategy_when_schwab_is_the_limit(self):
        bars = daily(32, False, start=date(2026, 10, 30))                    # spans ~45 calendar days
        folds = walk_forward_folds(bars, FoldSpec(10, 5))
        depth = sweep.data_depth("1m", bars, folds, FoldSpec(10, 5), 12)
        self.assertTrue(depth["provider_limited"])
        note = sweep._depth_note(depth, "1m", 40, DEFAULT_GATE)
        self.assertIn("Data depth, not strategy quality", note)
        self.assertIn("48 days of 1m history", note)
        self.assertIsNone(sweep._depth_note(depth, "1m", 150, DEFAULT_GATE))
        swing = sweep.data_depth("1d", TWELVE_YEARS, walk_forward_folds(TWELVE_YEARS, FoldSpec(504, 126), max_folds=12),
                                 FoldSpec(504, 126), 12)
        self.assertIn("fold limit 12", sweep._depth_note(swing, "1d", 60, DEFAULT_GATE))

    def test_cache_load_flags_a_shallow_cache(self):
        with TemporaryDirectory() as folder:
            db = Path(folder) / "primary.sqlite3"
            migrate_database(db)
            store_daily(db, "TST", daily(300, True, start=date(2025, 6, 2)))
            result = asyncio.run(horizons.load_bars("TST", "swing", "1d", db_path=db,
                                                    end=datetime(2026, 12, 16, tzinfo=UTC)))
            self.assertTrue(result["depth_limited"])
            self.assertIn("Data depth: bars start 2025-06-02", result["message"])
            self.assertEqual(result["source"], "schwab")

    def test_cli_lookback_flag(self):
        from scripts import run_sweep
        args = run_sweep.parse_args(["--out", "x.json", "--horizons", "swing", "--lookback-days", "5500"])
        self.assertEqual(args.lookback_map, {"1d": 5_500})
        args = run_sweep.parse_args(["--out", "x.json", "--horizons", "scalp,swing", "--lookback-days", "1d=6000,5m=200"])
        self.assertEqual(args.lookback_map, {"1d": 6_000, "5m": 200})
        for value in ("1m=60", "1d=abc", "15m=100"):
            with self.subTest(value=value), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                run_sweep.parse_args(["--out", "x.json", "--horizons", "scalp,swing", "--lookback-days", value])


def closes_bars(closes, start=date(2024, 1, 2)):
    out, day = [], start
    for price in closes:
        while day.weekday() >= 5:
            day += timedelta(days=1)
        out.append({"timestamp": f"{day.isoformat()}T14:30:00Z", "open": price, "high": price * 1.002,
                    "low": price * 0.998, "close": price, "volume": 1000})
        day += timedelta(days=1)
    return out


class RsiReversionTests(unittest.TestCase):
    def test_buys_oversold_pullbacks_and_exits_overbought(self):
        prices = [100 + i for i in range(30)] + [127, 125, 123] + [127, 131, 135]
        bars = closes_bars(prices)
        points = evaluate_signal("rsi_reversion", bars, {"period": 2, "oversold": 10, "overbought": 90,
                                                          "trend_sma": 20})
        self.assertFalse(points[18]["ready"])                              # SMA(20) still warming up
        self.assertTrue(points[19]["ready"])
        self.assertEqual(points[29]["signal"], -1)                         # steady rise: RSI(2) overbought
        self.assertEqual(points[32]["signal"], 1)                          # sharp pullback above the SMA
        self.assertEqual(points[35]["signal"], -1)
        self.assertIn("oversold", points[32]["reason"])

    def test_trend_filter_blocks_entries_below_the_average(self):
        prices = [150 - i for i in range(40)]                              # falling knife
        bars = closes_bars(prices)
        filtered = evaluate_signal("rsi_reversion", bars, {"trend_sma": 20})
        unfiltered = evaluate_signal("rsi_reversion", bars, {"trend_sma": 0})
        self.assertFalse(any(p["signal"] == 1 for p in filtered))
        self.assertTrue(any(p["signal"] == 1 for p in unfiltered))

    def test_no_lookahead_and_deterministic(self):
        prices = [100 + (i % 7) * 1.3 - (i % 3) * 0.9 + i * 0.05 for i in range(80)]
        bars = closes_bars(prices)
        settings = {"period": 3, "oversold": 15, "overbought": 85, "trend_sma": 30}
        full = evaluate_signal("rsi_reversion", bars, settings)
        for split in (31, 45, 79):
            self.assertEqual(evaluate_signal("rsi_reversion", bars[:split], settings), full[:split])
        self.assertEqual(evaluate_signal("rsi_reversion", bars, settings), full)

    def test_settings_are_validated_and_clamped(self):
        bars = closes_bars([100 + i for i in range(10)])
        for bad in ({"oversold": 90, "overbought": 10}, {"trend_sma": -1}, {"trend_sma": 2.5}, {"period": 0}):
            with self.subTest(settings=bad), self.assertRaises(ValueError):
                evaluate_signal("rsi_reversion", bars, bad)
        clean = clamp_settings(["rsi_reversion"], {"rsi_reversion": {"period": 50, "oversold": 0, "trend_sma": 999,
                                                                      "junk": 1}})
        self.assertEqual(clean["rsi_reversion"], {"period": 10, "oversold": 1.0, "trend_sma": 300})

    def test_family_is_swing_only_bounded_and_counted(self):
        self.assertIn("rsi_reversion", sweep.HORIZON_FAMILIES["swing"])
        self.assertNotIn("rsi_reversion", sweep.HORIZON_FAMILIES["scalp"])
        self.assertNotIn("rsi_reversion", sweep.HORIZON_FAMILIES["intraday"])
        for variant in sweep.FAMILIES["rsi_reversion"]:
            values = variant["rsi_reversion"]
            self.assertTrue(all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values.values()))
            self.assertEqual(clamp_settings(["rsi_reversion"], variant), variant)   # inside the live bounds
        candidates = sweep.candidates_for("rsi_reversion", "swing")
        self.assertLessEqual(len(candidates), sweep.MAX_CANDIDATES_PER_FAMILY)
        per_family = {f: len(sweep.candidates_for(f, "swing")) for f in sweep.HORIZON_FAMILIES["swing"]}
        self.assertEqual(sweep.trial_count("swing", ("1d",)), sum(per_family.values()))
        name, settings, votes = signal_series("rsi_reversion", TWELVE_YEARS[:400],
                                              sweep.FAMILIES["rsi_reversion"][0])
        self.assertEqual((name, len(votes)), ("rsi_reversion", 400))


if __name__ == "__main__":
    unittest.main()
