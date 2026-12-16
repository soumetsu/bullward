"""Regression tests for the independent Wave 7 backtest/sweep review."""
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import math
import unittest
from unittest import mock

from backend import backtest, exits, strategy_picker, sweep
from backend.backtest import BacktestRequest, max_drawdown, simulate_bars
from backend.horizons import FoldSpec
from backend.scorecard import GateConfig, build_scorecard
from backend.tests.test_backtest_engine import OPEN, bar, request
from backend.timeframes import session_bounds


def _daily(prices, start=date(2025, 3, 3)):
    out, day = [], start
    for o, h, l, c in prices:
        while not session_bounds(day):
            day += timedelta(days=1)
        out.append({"timestamp": session_bounds(day)[0].strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "open": o, "high": h, "low": l, "close": c, "volume": 1000,
                    "bid": None, "ask": None})
        day += timedelta(days=1)
    return out


def _profile(**changes):
    return {**exits.default_profile("swing").to_dict(), "stop_atr": 10.0, "target_atr": None,
            "trail_atr": None, "breakeven_after_r": None, "scale_out": [],
            "max_hold_bars": None, "flatten": "none", **changes}


def _profile_run(profile, *, regimes=None, flatten_eod=False):
    bars = _daily([(100, 101, 99, 100), (100, 101, 99, 100), (101, 102, 100, 101),
                   (102, 103, 101, 102), (103, 104, 102, 102.5), (80, 82, 79, 81)])
    req = request(interval_minutes=390, horizon="swing", exit_profile=profile, flatten_eod=flatten_eod,
                  half_spread_bps=0, min_half_spread=0, slippage_bps=0, exec_delay_ms=0)
    plan = {"primary": "ema_cross", "votes": {"ema_cross": [1, 0, 0, 0, -1, 0]},
            "atrs": [1.0] * len(bars), "exit_profile": profile}
    if regimes is not None:
        plan["regimes"] = regimes
    return bars, simulate_bars(bars, req, plan)


class CausalExitTests(unittest.TestCase):
    def test_profile_signal_reversal_fills_at_next_open(self):
        bars, result = _profile_run(_profile(signal_reversal=True, regime_exit=False))
        trade, = result["trades"]
        self.assertEqual(trade["exit_time"], bars[5]["timestamp"])
        self.assertEqual(trade["exit_reference"], 80.0)
        legacy = simulate_bars(
            bars,
            request(interval_minutes=390, horizon="swing", flatten_eod=False, stop_atr=10,
                    target_atr=0, half_spread_bps=0, min_half_spread=0, slippage_bps=0,
                    exec_delay_ms=0),
            {"primary": "ema_cross", "votes": {"ema_cross": [1, 0, 0, 0, -1, 0]},
             "atrs": [1.0] * len(bars)},
        )
        legacy_trade, = legacy["trades"]
        self.assertEqual(legacy_trade["exit_reference"], trade["exit_reference"])

    def test_profile_regime_exit_fills_at_next_open(self):
        bars, result = _profile_run(_profile(signal_reversal=False, regime_exit=True),
                                    regimes=["trend", "trend", "trend", "trend", "range", "range"])
        trade, = result["trades"]
        self.assertEqual(trade["exit_time"], bars[5]["timestamp"])
        self.assertEqual(trade["exit_reference"], 80.0)

    def test_profile_flatten_none_overrides_request_default(self):
        bars, result = _profile_run(_profile(signal_reversal=True, regime_exit=False), flatten_eod=True)
        trade, = result["trades"]
        self.assertEqual(trade["entry_time"], bars[1]["timestamp"])
        self.assertEqual(trade["exit_reference"], 80.0)


class FailClosedMetricsTests(unittest.TestCase):
    @staticmethod
    def card(equities, gate=None):
        trades = [{"net_pnl": 1.0, "gross_pnl": 1.0, "r_multiple": 0.01}] * 10
        return build_scorecard(
            symbol="SPY", horizon="swing", strategy="ema_cross", params={}, exit_profile=None,
            interval="1d", interval_minutes=390, oos_trades=trades, oos_equities=equities,
            starting_equity=10_000.0, total_costs=0.0, fold_net=[1.0], trials=1,
            period={"start": None, "end": None},
            gate=gate or {"min_profit_factor": 1.0, "max_drawdown_pct": 50.0, "min_trades": 10,
                          "min_positive_fold_fraction": 0.0})

    def test_empty_and_nonfinite_curves_fail_drawdown_check(self):
        for equities in ([], [10_000.0, 100.0, math.nan]):
            with self.subTest(equities=equities):
                card = self.card(equities)
                check = next(item for item in card["checks"] if item["name"] == "max_drawdown")
                self.assertFalse(check["ok"])
        self.assertEqual(max_drawdown([10_000.0, 100.0, math.nan]), (math.inf, math.inf))

    def test_direct_gate_construction_rejects_out_of_bounds_values(self):
        for kwargs in ({"min_profit_factor": 0.1}, {"min_trades": 0},
                       {"min_positive_fold_fraction": -1.0}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                GateConfig(**kwargs)


class PositionAggregationTests(unittest.TestCase):
    def test_scale_out_legs_count_as_one_position(self):
        profile = {**exits.default_profile("swing").to_dict(), "trail_atr": None,
                   "breakeven_after_r": None, "max_hold_bars": None, "flatten": "none"}
        bars = [bar(0, 100, 100.5, 99.5, 100), bar(1, 100, 101, 99.8, 100.5),
                bar(2, 101, 105.5, 100.8, 104), bar(3, 104, 104.5, 103.5, 104),
                bar(4, 104, 104, 104, 104)]
        result = simulate_bars(
            bars, request(exit_profile=profile, flatten_eod=False, risk_pct=0.01),
            {"primary": "ema_cross", "votes": {"ema_cross": [1, 0, 0, 0, 0]},
             "atrs": [1.0] * len(bars), "exit_profile": profile})
        trade, = result["trades"]
        self.assertEqual(len(trade["legs"]), 2)
        self.assertEqual(trade["legs"][0]["exit_reason"], "scale_out")
        self.assertEqual(trade["quantity"], sum(leg["quantity"] for leg in trade["legs"]))
        self.assertAlmostEqual(trade["net_pnl"], result["ending_equity"] - 10_000, places=4)
        metrics = backtest.summarize(result["trades"], result["curve"], result["totals"], 10_000)
        self.assertEqual((metrics["trades"], metrics["wins"], metrics["win_rate"]), (1, 1, 100.0))
        self.assertEqual(metrics["expectancy_r"], trade["r_multiple"])

    def test_identical_negative_returns_have_negative_t_and_high_p(self):
        result = sweep.multiple_testing([-2.0, -2.0, -2.0], 10)
        self.assertLess(result["t_stat"], -1000)
        self.assertGreater(result["p_value"], 0.99)


class SweepStateTests(unittest.TestCase):
    def test_bankruptcy_does_not_rebase_the_next_fold_to_one_dollar(self):
        bars = [{"timestamp": f"2025-01-0{i + 1}T14:30:00Z", "open": float(i), "high": 2.0,
                 "low": 0.5, "close": 1.0, "volume": 1, "bid": None, "ask": None} for i in range(4)]
        folds = [
            {"fold": 1, "train": (0, 1), "test": (1, 2), "train_start": "a", "train_end": "b",
             "test_start": "c", "test_end": "d"},
            {"fold": 2, "train": (2, 3), "test": (3, 4), "train_start": "e", "train_end": "f",
             "test_start": "g", "test_end": "h"},
        ]
        candidate = {"family": "ema_cross", "variant": 0, "params": {}, "profile_index": 0,
                     "exit_profile": exits.default_profile("swing").to_dict()}
        calls = []

        def fake_sim(segment, req, plan):
            calls.append((segment[0]["open"], req.starting_equity))
            if segment[0]["open"] == 0.0:  # first train
                return {"trades": [], "curve": [{"equity": 100.0}], "totals": {}}
            if segment[0]["open"] == 1.0:  # first test: ruin
                return {"trades": [{"net_pnl": -150.0, "gross_pnl": -150.0, "r_multiple": -1.5}],
                        "curve": [{"equity": -50.0}], "totals": {}}
            raise AssertionError("No later fold may run after bankruptcy")

        cache = {"votes": {("ema_cross", 0): [0, 0, 0, 0]}, "atrs": [1.0] * 4, "regimes": None}
        with mock.patch.object(sweep, "walk_forward_folds", return_value=folds), \
                mock.patch.object(sweep, "candidates_for", return_value=[candidate]), \
                mock.patch.object(sweep, "_series_cache", return_value=cache), \
                mock.patch.object(sweep, "simulate_bars", side_effect=fake_sim):
            result = sweep.evaluate_series("SPY", "swing", "1d", bars, families=("ema_cross",),
                                           fold_spec=FoldSpec(1, 1), starting_equity=100.0)
        detail = result[0]["detail"]
        self.assertEqual([fold["test_net_pnl"] for fold in detail["folds"]], [-150.0, 0.0])
        self.assertEqual(calls, [(0.0, 100.0), (1.0, 100.0)])

    def test_max_folds_changes_checkpoint_config_hash(self):
        with TemporaryDirectory(dir=".bullward-local/tmp") as folder:
            checkpoint = Path(folder) / "checkpoint.json"
            common = dict(symbols=["SPY"], horizons=["swing"], bars_for=lambda *args: [],
                          families={"swing": ("ema_cross",)}, max_exit_profiles=1, checkpoint=checkpoint,
                          now=datetime(2026, 12, 16, tzinfo=UTC))
            first = sweep.run_sweep(max_folds=1, **common)
            second = sweep.run_sweep(max_folds=2, **common)
        self.assertNotEqual(first["config_hash"], second["config_hash"])
        self.assertEqual(second["config"]["max_folds"], 2)


class PickerCausalityTests(unittest.TestCase):
    def test_picker_requires_matching_interval_and_past_period(self):
        req = request(strategy="ai", interval_minutes=15, start=OPEN)
        base = {"symbol": req.symbol, "horizon": None, "strategy": "macd", "passed": True,
                "metrics": {"net_pnl_after_tax": 1.0, "trades": 100}, "checks": []}
        cards = [
            {**base, "interval": "1h", "period": {"end": (OPEN - timedelta(days=1)).isoformat()}},
            {**base, "interval": "15m", "period": {"end": (OPEN + timedelta(days=1)).isoformat()}},
            {**base, "interval": "15m", "period": {"end": (OPEN - timedelta(days=1)).isoformat()}},
        ]
        verdicts = strategy_picker.scorecard_index(cards, req)
        self.assertEqual(list(verdicts), ["macd"])
        self.assertEqual(verdicts["macd"]["interval"], "15m")


if __name__ == "__main__":
    unittest.main()
