"""Deterministic tests for the cost-aware backtest engine: fills, costs, stops, metrics, causality."""
from datetime import UTC, datetime, timedelta
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from backend import backtest
from backend.backtest import (BacktestRequest, load_bars, resolve_strategy, run_backtest, signal_series,
                              simulate_bars, summarize, max_drawdown, ratio_metrics)
from backend.indicators import evaluate_strategy, list_strategies
from backend.observations import initialize_database, record_observation

OPEN = datetime(2026, 7, 15, 13, 30, tzinfo=UTC)  # 09:30 ET, a regular Wednesday session


def stamp(minute):
    return (OPEN + timedelta(minutes=minute)).strftime("%Y-%m-%dT%H:%M:%SZ")


def bar(minute, o, h, l, c, volume=1000, **extra):
    return {"timestamp": stamp(minute), "open": o, "high": h, "low": l, "close": c, "volume": volume,
            "bid": None, "ask": None, **extra}


def request(**overrides):
    values = dict(symbol="TEST", source="webull", start=OPEN, end=OPEN + timedelta(hours=7),
                  strategy="rsi", starting_equity=10_000, risk_pct=0.01, stop_atr=1, target_atr=2,
                  half_spread_bps=0, min_half_spread=0.01, slippage_bps=1, commission_per_share=0.005,
                  sec_fee_per_million=27.8, taf_per_share=0.000166, taf_max=8.30)
    values.update(overrides)
    return BacktestRequest(**values)


def run_with_votes(bars, votes, req, atr=1.0):
    with mock.patch.object(backtest, "signal_series", return_value=("rsi", {}, votes)), \
            mock.patch.object(backtest, "atr_series", return_value=[atr] * len(bars)):
        return simulate_bars(bars, req)


def synthetic(count=240, start_minute=0):
    bars = []
    price = 100.0
    for index in range(count):
        drift = 0.6 * math.sin(index / 9) + 0.25 * math.sin(index / 3.1) + 0.02 * (index % 17 - 8)
        o = price
        c = 100 + drift + index * 0.01
        h, l = max(o, c) + 0.05 + 0.03 * (index % 5), min(o, c) - 0.05 - 0.02 * (index % 7)
        bars.append(bar(start_minute + index, round(o, 4), round(h, 4), round(l, 4), round(c, 4),
                        volume=1000 + 37 * (index % 11)))
        price = c
    return bars


class FillAndCostTests(unittest.TestCase):
    def test_target_fill_costs_match_hand_computation(self):
        bars = [bar(0, 100, 100.5, 99.5, 100), bar(1, 100, 101, 99.8, 100.5),
                bar(2, 101, 102.5, 100.8, 102.2), bar(3, 102, 102, 102, 102)]
        result = run_with_votes(bars, [1, 0, 0, 0], request())
        trade, = result["trades"]
        # Size = floor(10000*0.01 / ((1 + 0.01) * 1)) = 99; cash cap floor(10000/100) = 100.
        self.assertEqual(trade["quantity"], 99)
        # Decided on bar 0's close, filled at bar 1's open: 100 + 0.01 half-spread + 0.01 slippage.
        self.assertEqual(trade["entry_time"], stamp(1))
        self.assertAlmostEqual(trade["entry_price"], 100.02)
        # Target 102 is a limit: bar 2 high 102.5 minus 0.01 half-spread reaches it; no spread or slippage.
        self.assertEqual(trade["exit_reason"], "target")
        self.assertAlmostEqual(trade["exit_price"], 102)
        self.assertAlmostEqual(trade["gross_pnl"], 198)
        sec = 99 * 102 * 27.8 / 1_000_000
        taf = 0.000166 * 99
        costs = 0.99 + 0.99 + 2 * 0.495 + sec + taf
        self.assertAlmostEqual(trade["costs"], costs, places=6)
        self.assertAlmostEqual(trade["net_pnl"], 198 - costs, places=6)
        self.assertAlmostEqual(trade["r_multiple"], (198 - costs) / 99, places=6)
        self.assertAlmostEqual(result["ending_equity"], 10_000 + 198 - costs, places=6)
        totals = result["totals"]
        self.assertAlmostEqual(totals["spread_cost"], 0.99)
        self.assertAlmostEqual(totals["slippage_cost"], 0.99)
        self.assertAlmostEqual(totals["commission"], 0.99)
        self.assertAlmostEqual(totals["fees"], sec + taf)

    def test_recorded_quote_spread_is_used(self):
        bars = [bar(0, 100, 100.5, 99.5, 100, bid=99.95, ask=100.05), bar(1, 100, 100.2, 99.9, 100),
                bar(2, 100, 100.1, 99.9, 100)]
        result = run_with_votes(bars, [1, 0, 0], request(slippage_bps=0, commission_per_share=0))
        trade, = result["trades"]
        self.assertAlmostEqual(trade["entry_price"], 100.05)  # half of the recorded 0.10 spread
        self.assertEqual(result["quote_counts"]["recorded"], 1)

    def test_stop_wins_when_bar_touches_both(self):
        bars = [bar(0, 100, 100.5, 99.5, 100), bar(1, 100, 100.4, 99.8, 100.2),
                bar(2, 100, 102.5, 98.9, 101), bar(3, 101, 101, 101, 101)]
        trade, = run_with_votes(bars, [1, 0, 0, 0], request())["trades"]
        self.assertEqual(trade["exit_reason"], "stop")
        self.assertAlmostEqual(trade["exit_reference"], 99)
        self.assertAlmostEqual(trade["exit_price"], 99 - 0.01 - 99 * 0.0001)
        self.assertAlmostEqual(trade["gross_pnl"], -99)

    def test_gap_through_stop_fills_at_open(self):
        bars = [bar(0, 100, 100.5, 99.5, 100), bar(1, 100, 100.4, 99.8, 100.2),
                bar(2, 98.5, 98.8, 98.0, 98.2), bar(3, 98, 98, 98, 98)]
        trade, = run_with_votes(bars, [1, 0, 0, 0], request())["trades"]
        self.assertEqual(trade["exit_reason"], "stop_gap")
        self.assertAlmostEqual(trade["exit_reference"], 98.5)

    def test_stop_checked_on_entry_bar_after_open(self):
        bars = [bar(0, 100, 100.5, 99.5, 100), bar(1, 100, 100.1, 98.7, 99.0), bar(2, 99, 99, 99, 99)]
        trade, = run_with_votes(bars, [1, 0, 0], request())["trades"]
        self.assertEqual((trade["exit_reason"], trade["exit_time"]), ("stop", stamp(1)))

    def test_signal_exit_fills_next_open_and_sizing_caps_by_cash(self):
        bars = [bar(0, 100, 100, 100, 100), bar(1, 100, 100.3, 99.97, 100.2),
                bar(2, 100.4, 100.6, 100.3, 100.5), bar(3, 100.7, 100.8, 100.6, 100.7), bar(4, 101, 101, 101, 101)]
        req = request(stop_atr=0.5, target_atr=0)
        trade, = run_with_votes(bars, [1, 0, -1, 0, 0], req, atr=0.1)["trades"]
        # By risk: floor(100 / (0.05 + 0.01)) = 1666, capped by cash at floor(10000/100) = 100.
        self.assertEqual(trade["quantity"], 100)
        self.assertEqual((trade["exit_reason"], trade["exit_time"]), ("signal_exit", stamp(3)))
        self.assertAlmostEqual(trade["exit_reference"], 100.7)

    def test_short_entries_need_allow_short(self):
        bars = [bar(0, 100, 100, 100, 100), bar(1, 100, 100.2, 99.9, 100), bar(2, 100, 100, 100, 100)]
        self.assertEqual(run_with_votes(bars, [-1, 0, 0], request())["trades"], [])
        trade, = run_with_votes(bars, [-1, 0, 0], request(allow_short=True))["trades"]
        self.assertEqual(trade["direction"], "short")
        self.assertAlmostEqual(trade["entry_price"], 100 - 0.01 - 0.01)


class TimeExitTests(unittest.TestCase):
    def test_zero_dte_flattens_at_1530_and_blocks_later_entries(self):
        # 15:28 ET = 19:28Z in July (EDT). Minute offset from 13:30Z is 358.
        bars = [bar(358, 100, 100, 100, 100), bar(359, 100, 100.2, 99.9, 100.1),
                bar(360, 100.2, 100.3, 100.1, 100.2), bar(361, 100.2, 100.3, 100.1, 100.2),
                bar(362, 100.2, 100.2, 100.2, 100.2)]
        result = run_with_votes(bars, [1, 0, 1, 0, 0], request(zero_dte=True))
        trade, = result["trades"]
        self.assertEqual((trade["exit_reason"], trade["exit_time"]), ("0dte_flatten", stamp(360)))
        self.assertIn("No 0DTE entries after the flatten time.", [item["reason"] for item in result["skipped"]])

    def test_session_close_flatten(self):
        bars = [bar(387, 100, 100, 100, 100), bar(388, 100, 100.2, 99.9, 100.1), bar(389, 100.1, 100.2, 100, 100.15)]
        trade, = run_with_votes(bars, [1, 0, 0], request())["trades"]
        self.assertEqual(trade["exit_reason"], "session_close")
        self.assertAlmostEqual(trade["exit_reference"], 100.15)

    def test_flatten_time_bounds(self):
        with self.assertRaises(ValueError):
            request(flatten_time="15:50")
        self.assertEqual(request(flatten_time="15:45").flatten_time, "15:45")


class MetricsTests(unittest.TestCase):
    def test_drawdown_profit_factor_expectancy_and_cost_drag(self):
        trades = [{"net_pnl": 10, "gross_pnl": 12, "r_multiple": 1.0}, {"net_pnl": -5, "gross_pnl": -4, "r_multiple": -0.5},
                  {"net_pnl": 20, "gross_pnl": 21, "r_multiple": 2.0}, {"net_pnl": -5, "gross_pnl": -5, "r_multiple": -0.5}]
        curve = [{"time": "a", "equity": 110}, {"time": "b", "equity": 99}, {"time": "c", "equity": 120}]
        totals = {"spread_cost": 2, "slippage_cost": 1, "commission": 0.5, "fees": 0.5}
        metrics = summarize(trades, curve, totals, 100)
        self.assertEqual(metrics["net_pnl"], 20)
        self.assertEqual(metrics["gross_pnl"], 24)
        self.assertEqual(metrics["total_costs"], 4)
        self.assertAlmostEqual(metrics["cost_drag_pct"], 4 / 24 * 100)
        self.assertEqual(metrics["max_drawdown"], 11)
        self.assertAlmostEqual(metrics["max_drawdown_pct"], 10)
        self.assertEqual(metrics["profit_factor"], 3)
        self.assertEqual(metrics["win_rate"], 50)
        self.assertEqual(metrics["expectancy_r"], 0.5)
        self.assertEqual(metrics["expectancy"], 5)

    def test_sharpe_and_sortino_by_hand(self):
        # Returns +10%, -10%, +10%: mean 1/30, sample std sqrt(((2/30)^2*2 + (4/30)^2)/2) = sqrt(0.0133..).
        sharpe, sortino = ratio_metrics([100, 110, 99, 108.9], 4)
        mean = (0.1 - 0.1 + 0.1) / 3
        std = math.sqrt(((0.1 - mean) ** 2 * 2 + (-0.1 - mean) ** 2) / 2)
        downside = math.sqrt(0.01 / 3)
        self.assertAlmostEqual(sharpe, mean / std * 2)
        self.assertAlmostEqual(sortino, mean / downside * 2)
        self.assertEqual(ratio_metrics([100, 101], 4), (None, None))

    def test_no_losses_gives_null_profit_factor(self):
        metrics = summarize([{"net_pnl": 1, "gross_pnl": 1, "r_multiple": 1}], [{"time": "a", "equity": 101}],
                            {"spread_cost": 0, "slippage_cost": 0, "commission": 0, "fees": 0}, 100)
        self.assertIsNone(metrics["profit_factor"])
        self.assertEqual(max_drawdown([100, 101]), (0.0, 0.0))


class StrategyTests(unittest.TestCase):
    def test_series_matches_registry_evaluate_strategy(self):
        bars = synthetic(200)
        for item in list_strategies():
            name, _, votes = signal_series(item["name"], bars)
            for index in (30, 60, 99, 140, 199):
                expected = evaluate_strategy(item["name"], bars[:index + 1])["signal"]
                self.assertEqual(votes[index], expected, f"{name} at {index}")
        _, _, votes = signal_series("macd+rsi", bars)
        self.assertEqual(votes[150], evaluate_strategy("MACD+RSI", bars[:151])["signal"])

    def test_resolve_names(self):
        self.assertEqual(resolve_strategy("sma")[0], "sma")
        self.assertEqual(resolve_strategy("rsi + adx")[0], "RSI+ADX")
        self.assertEqual(resolve_strategy("ema")[0], "ema_cross")
        self.assertEqual(resolve_strategy("vwap+orb")[0], "vwap+orb")
        with self.assertRaises(ValueError):
            resolve_strategy("magic")

    def test_engine_is_causal(self):
        bars = synthetic(240)
        req = request(strategy="RSI+EMA+VWAP", stop_atr=1.5, target_atr=3)
        full = simulate_bars(bars, req)
        cut = 160
        altered = bars[:cut] + [{**item, "open": item["open"] * 1.5, "high": item["high"] * 1.6,
                                 "low": item["low"] * 1.4, "close": item["close"] * 1.55} for item in bars[cut:]]
        changed = simulate_bars(altered, req)
        self.assertEqual(full["curve"][:cut], changed["curve"][:cut])
        before = [trade for trade in full["trades"] if trade["exit_time"] < stamp(cut)]
        self.assertEqual(before, [t for t in changed["trades"] if t["exit_time"] < stamp(cut)])
        self.assertTrue(full["trades"])


class StorageTests(unittest.TestCase):
    def test_observations_build_bars_with_quotes_and_legacy_fields_remain(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "test.sqlite3"
            initialize_database(db)
            for index in range(40):
                moment = OPEN + timedelta(minutes=index, seconds=5)
                price = 100 + math.sin(index / 3)
                record_observation(db, {"id": "TEST", "price": round(price, 3), "time": int(moment.timestamp() * 1000),
                                        "bid": round(price - 0.02, 3), "ask": round(price + 0.02, 3),
                                        "day_volume": 1000 + index * 50}, moment)
            req = request(strategy="sma", short=3, long=5, end=OPEN + timedelta(minutes=40))
            bars = load_bars(db, "TEST", "webull", req.start, req.end)
            self.assertEqual(len(bars), 40)
            result = run_backtest(db, req)
            self.assertIn("shares", result)
            self.assertIn("signals", result)
            report = result["report"]
            self.assertEqual(report["bars"]["with_quotes"], report["bars"]["count"])
            self.assertEqual(report["fills_by_quote"]["assumed"], 0)
            metrics = report["metrics"]
            self.assertAlmostEqual(metrics["net_pnl"], metrics["ending_equity"] - metrics["starting_equity"], places=4)
            self.assertAlmostEqual(metrics["net_pnl"], metrics["gross_pnl"] - metrics["total_costs"], places=4)


if __name__ == "__main__":
    unittest.main()
