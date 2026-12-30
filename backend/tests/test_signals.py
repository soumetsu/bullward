from datetime import UTC, datetime, timedelta
import unittest

from backend.indicators import (
    SIGNAL_REGISTRY,
    evaluate_signal,
    evaluate_strategy,
    list_signals,
    list_strategies,
)


def make_bars(prices, *, volumes=None, width=0.4):
    start = datetime(2026, 12, 14, 14, 30, tzinfo=UTC)
    volumes = volumes if volumes is not None else [100] * len(prices)
    return [
        {
            "timestamp": (start + timedelta(minutes=index)).isoformat(),
            "open": price - 0.05,
            "high": price + width / 2,
            "low": price - width / 2,
            "close": price,
            "volume": volumes[index],
            "ended": True,
        }
        for index, price in enumerate(prices)
    ]


class SingleSignalTests(unittest.TestCase):
    def test_registry_exposes_every_required_signal(self):
        expected = {
            "rsi", "ema_cross", "vwap", "macd", "orb", "adx", "sma_cross", "rsi_reversion",
            "supertrend", "ema_pullback", "nr7_breakout", "rs_leader",
        }
        self.assertEqual(set(list_signals()), expected)
        self.assertEqual(set(SIGNAL_REGISTRY), expected)

    def test_each_signal_emits_a_deterministic_direction_strength_and_reason(self):
        cases = {
            "rsi": (make_bars([10, 10, 11, 12, 13, 14]), {"period": 3}),
            "ema_cross": (make_bars([10, 10, 11, 13, 16, 20]), {"short": 2, "long": 4}),
            "sma_cross": (make_bars([10, 10, 11, 13, 16, 20]), {"short": 2, "long": 4}),
            "vwap": (make_bars([10, 10, 11, 12]), {}),
            "macd": (make_bars([10, 10, 10, 11, 13, 16, 20]), {"fast": 2, "slow": 4, "signal": 2}),
            "orb": (make_bars([10, 10.1, 9.9, 12]), {"opening_bars": 3}),
            "adx": (make_bars([10, 11, 12, 13, 14, 15, 16, 17]), {"period": 3, "threshold": 20}),
        }
        for name, (bars, settings) in cases.items():
            with self.subTest(name=name):
                first = evaluate_signal(name, bars, settings)
                second = evaluate_signal(name, bars, settings)
                self.assertEqual(first, second)
                self.assertEqual(len(first), len(bars))
                self.assertEqual(first[-1]["signal"], 1)
                self.assertTrue(first[-1]["ready"])
                self.assertGreaterEqual(first[-1]["strength"], 0)
                self.assertLessEqual(first[-1]["strength"], 1)
                self.assertGreaterEqual(first[-1]["confidence"], 0)
                self.assertLessEqual(first[-1]["confidence"], 1)
                self.assertTrue(first[-1]["reason"])
                self.assertTrue(all(point["signal"] in (-1, 0, 1) for point in first))

    def test_warmup_missing_volume_and_incomplete_bars_fail_closed(self):
        bars = make_bars([10, 11])
        for name, settings in (
            ("rsi", {"period": 3}),
            ("ema_cross", {"short": 2, "long": 4}),
            ("sma_cross", {"short": 2, "long": 4}),
            ("macd", {"fast": 2, "slow": 4, "signal": 2}),
            ("orb", {"opening_bars": 3}),
            ("adx", {"period": 3}),
        ):
            with self.subTest(name=name):
                point = evaluate_signal(name, bars, settings)[-1]
                self.assertFalse(point["ready"])
                self.assertEqual(point["signal"], 0)
        no_volume = [{key: value for key, value in bar.items() if key != "volume"} for bar in bars]
        self.assertFalse(evaluate_signal("vwap", no_volume)[-1]["ready"])
        bars[-1]["ended"] = False
        self.assertFalse(evaluate_signal("vwap", bars)[-1]["ready"])

    def test_all_per_bar_signals_have_no_lookahead(self):
        prices = [100 + index * 0.2 + (index % 4) * 0.07 for index in range(45)]
        bars = make_bars(prices)
        settings = {
            "rsi": {"period": 5},
            "ema_cross": {"short": 3, "long": 7},
            "sma_cross": {"short": 3, "long": 7},
            "vwap": {},
            "macd": {"fast": 3, "slow": 7, "signal": 3},
            "orb": {"opening_bars": 5},
            "adx": {"period": 5},
            "rsi_reversion": {"period": 2, "oversold": 30, "overbought": 70, "trend_sma": 10},
            "supertrend": {"period": 5, "multiplier": 2.5},
            "ema_pullback": {"fast": 4, "slow": 10, "rsi_period": 3},
            "nr7_breakout": {"window": 4, "trend_ema": 10},
            "rs_leader": {"lookback": 6, "trend_ema": 10},
        }
        split = 25
        for name in list_signals():
            with self.subTest(name=name):
                prefix = evaluate_signal(name, bars[:split], settings[name])
                full = evaluate_signal(name, bars, settings[name])
                self.assertEqual(full[:split], prefix)


class CombinedStrategyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.trend_bars = make_bars([100 + (index ** 2) * 0.04 for index in range(45)])

    def test_named_strategy_registry_and_all_combinations(self):
        names = {item["name"] for item in list_strategies()}
        self.assertEqual(names, {
            "RSI+EMA+VWAP", "MACD+RSI", "ORB+VWAP", "RSI+ADX", "EMA+MACD+ADX",
            "SUPERTREND+ADX", "PULLBACK+VWAP", "NR7+ADX", "RS+EMA",
        })
        for name in names:
            with self.subTest(name=name):
                result = evaluate_strategy(name, self.trend_bars)
                self.assertTrue(result["ready"])
                self.assertEqual(result["signal"], 1)
                self.assertGreater(result["score"], 0)
                self.assertEqual(set(result["votes"]), {
                    "RSI+EMA+VWAP": {"rsi", "ema_cross", "vwap"},
                    "MACD+RSI": {"macd", "rsi"},
                    "ORB+VWAP": {"orb", "vwap"},
                    "RSI+ADX": {"rsi", "adx"},
                    "EMA+MACD+ADX": {"ema_cross", "macd", "adx"},
                    "SUPERTREND+ADX": {"supertrend", "adx"},
                    "PULLBACK+VWAP": {"ema_pullback", "vwap"},
                    "NR7+ADX": {"nr7_breakout", "adx"},
                    "RS+EMA": {"rs_leader", "ema_cross"},
                }[name])
                self.assertTrue(result["reasons"])

    def test_adx_regime_filter_allows_trend_and_blocks_range(self):
        for strategy in ("RSI+ADX", "EMA+MACD+ADX"):
            with self.subTest(strategy=strategy):
                trend = evaluate_strategy(strategy, self.trend_bars)
                self.assertEqual(trend["regime"], "trend")
                self.assertEqual(trend["signal"], 1)

                sideways = make_bars([100 + (0.25 if index % 2 else -0.25) for index in range(45)])
                ranged = evaluate_strategy(strategy, sideways)
                self.assertTrue(ranged["ready"])
                self.assertEqual(ranged["regime"], "range")
                self.assertEqual(ranged["signal"], 0)
                self.assertTrue(any("Regime filter blocked" in reason for reason in ranged["reasons"]))

    def test_custom_weights_thresholds_and_all_agree(self):
        prices = [200] * 10 + [100 + index for index in range(20)]
        bars = make_bars(prices, volumes=[1000] * 10 + [1] * 20)
        weighted = evaluate_strategy({
            "name": "weighted-example",
            "components": [
                {"name": "rsi", "settings": {"period": 2}, "weight": 3},
                {"name": "vwap", "weight": 1},
            ],
            "agreement": "weighted_vote",
            "agreement_threshold": 0.4,
        }, bars)
        self.assertEqual(weighted["votes"]["rsi"]["signal"], 1)
        self.assertEqual(weighted["votes"]["vwap"]["signal"], -1)
        self.assertEqual(weighted["score"], 0.5)
        self.assertEqual(weighted["signal"], 1)

        blocked = evaluate_strategy({
            "components": [
                {"name": "rsi", "settings": {"period": 2}},
                "vwap",
            ],
            "agreement": "all_agree",
        }, bars)
        self.assertEqual(blocked["signal"], 0)

    def test_strategy_warmup_and_empty_input_are_neutral(self):
        warming = evaluate_strategy("RSI+EMA+VWAP", make_bars([100, 101]))
        self.assertFalse(warming["ready"])
        self.assertEqual(warming["signal"], 0)
        empty = evaluate_strategy("MACD+RSI", [])
        self.assertFalse(empty["ready"])
        self.assertEqual(empty["signal"], 0)
        self.assertEqual(empty["bar_count"], 0)

    def test_named_strategy_can_be_overridden_by_spec_without_mutating_registry(self):
        result = evaluate_strategy({
            "name": "RSI+EMA+VWAP",
            "agreement": "all_agree",
            "settings": {
                "rsi": {"period": 3},
                "ema_cross": {"short": 2, "long": 4},
            },
        }, self.trend_bars)
        self.assertEqual(result["agreement"], "all_agree")
        self.assertEqual(result["signal"], 1)
        self.assertEqual(
            next(item for item in list_strategies() if item["name"] == "RSI+EMA+VWAP")["agreement"],
            "weighted_vote",
        )


if __name__ == "__main__":
    unittest.main()
