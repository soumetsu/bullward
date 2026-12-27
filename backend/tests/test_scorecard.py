"""Scorecard shape, pass-bar validation and boundary tests for every check."""
import math
import unittest

from backend import scorecard
from backend.scorecard import DEFAULT_GATE, GateConfig, build_scorecard, merge_gate

CONTRACT_KEYS = {"symbol", "horizon", "strategy", "params", "exit_profile", "interval", "passed", "checks",
                 "metrics", "gate", "tax_rate", "period", "notes", "cost_profile", "data_depth", "benchmark", "cash_benchmark"}
METRIC_KEYS = {"net_pnl", "net_pnl_after_tax", "tax", "return_pct", "profit_factor", "max_drawdown_pct", "trades",
               "win_rate", "expectancy_r", "sharpe", "sortino", "cost_drag_pct", "folds_total", "folds_positive",
               "trials", "daily_sharpe", "daily_sortino", "daily_observations", "daily_risk_free_annual_rate", "tax_scenarios"}


def trade(net, gross=None, r=None):
    return {"net_pnl": net, "gross_pnl": net + 1.0 if gross is None else gross,
            "r_multiple": net / 100 if r is None else r}


def card(trades=None, equities=None, fold_net=None, gate=None, costs=10.0, trials=7, tax_rate=0.35):
    trades = trades if trades is not None else [trade(30.0), trade(-10.0), trade(20.0)]
    if equities is None:
        equities, value = [10_000.0], 10_000.0
        for item in trades:
            value += item["net_pnl"]
            equities.append(value)
    return build_scorecard(symbol="SPY", horizon="swing", strategy="ema_cross", params={"ema_cross": {"short": 9}},
                           exit_profile={"horizon": "swing"}, interval="1d", interval_minutes=390,
                           oos_trades=trades, oos_equities=equities, starting_equity=10_000.0,
                           total_costs=costs, fold_net=fold_net if fold_net is not None else [1.0, 2.0, -1.0],
                           trials=trials, period={"start": "2020-01-02T14:30:00Z", "end": "2021-01-04T14:30:00Z"},
                           gate=gate, tax_rate=tax_rate)


def check(result, name):
    return next(item for item in result["checks"] if item["name"] == name)


LOOSE = dict(min_profit_factor=1.0, max_drawdown_pct=50, min_trades=10, min_positive_fold_fraction=0.0)


class ShapeTests(unittest.TestCase):
    def test_scorecard_has_exactly_the_contract_shape(self):
        result = card()
        self.assertEqual(set(result), CONTRACT_KEYS)
        self.assertEqual(set(result["metrics"]), METRIC_KEYS)
        self.assertEqual([c["name"] for c in result["checks"]], list(scorecard.CHECK_NAMES))
        for item in result["checks"]:
            self.assertEqual(set(item), {"name", "label", "value", "threshold", "ok"})
            self.assertIsInstance(item["ok"], bool)
            self.assertTrue(item["label"])
        self.assertEqual(result["tax_rate"], 0.35)
        self.assertEqual(result["gate"], DEFAULT_GATE.to_dict())
        self.assertEqual(set(result["period"]), {"start", "end"})
        self.assertEqual(result["metrics"]["trials"], 7)

    def test_metrics_come_from_the_given_oos_trades(self):
        result = card()
        metrics = result["metrics"]
        self.assertAlmostEqual(metrics["net_pnl"], 40.0)
        self.assertAlmostEqual(metrics["tax"], 14.0)
        self.assertAlmostEqual(metrics["net_pnl_after_tax"], 26.0)
        self.assertAlmostEqual(metrics["profit_factor"], 5.0)
        self.assertAlmostEqual(metrics["win_rate"], 200 / 3)
        self.assertAlmostEqual(metrics["expectancy_r"], 0.4 / 3)
        self.assertEqual(metrics["trades"], 3)
        self.assertEqual((metrics["folds_total"], metrics["folds_positive"]), (3, 2))
        # Cost drag = total costs / |gross P&L before costs|.
        self.assertAlmostEqual(metrics["cost_drag_pct"], 10.0 / 43.0 * 100)
        self.assertAlmostEqual(metrics["max_drawdown_pct"], 10 / 10_030 * 100)

    def test_default_gate_values_match_the_contract(self):
        self.assertEqual(DEFAULT_GATE.to_dict(), {"min_profit_factor": 1.3, "max_drawdown_pct": 10.0,
                                                  "min_trades": 100, "min_positive_fold_fraction": 0.5,
                                                  "require_net_after_tax_positive": True})

    def test_failing_card_says_which_checks_failed(self):
        result = card()  # 3 trades < 100
        self.assertFalse(result["passed"])
        self.assertIn("min_trades", result["notes"][-1])


class GateBoundaryTests(unittest.TestCase):
    def many(self, count, win=10.0, loss=-5.0, wins=None):
        wins = count // 2 if wins is None else wins
        return [trade(win) for _ in range(wins)] + [trade(loss) for _ in range(count - wins)]

    def test_net_positive_after_tax_boundary(self):
        gate = merge_gate(LOOSE)
        self.assertTrue(check(card([trade(0.01)], gate=gate), "net_positive_after_tax")["ok"])
        self.assertFalse(check(card([trade(0.0)], gate=gate), "net_positive_after_tax")["ok"])
        self.assertFalse(check(card([trade(-0.01)], gate=gate), "net_positive_after_tax")["ok"])
        relaxed = merge_gate({**LOOSE, "require_net_after_tax_positive": False})
        self.assertTrue(check(card([trade(-0.01)], gate=relaxed), "net_positive_after_tax")["ok"])

    def test_profit_factor_boundary(self):
        # PF = 13 / 10 = 1.3 exactly passes the default 1.3; 12.99 / 10 does not.
        at = card([trade(13.0), trade(-10.0)])
        under = card([trade(12.99), trade(-10.0)])
        over = card([trade(13.01), trade(-10.0)])
        self.assertTrue(check(at, "profit_factor")["ok"])
        self.assertFalse(check(under, "profit_factor")["ok"])
        self.assertTrue(check(over, "profit_factor")["ok"])
        self.assertEqual(check(at, "profit_factor")["threshold"], 1.3)
        # No losing trades: undefined profit factor passes only with a positive net.
        self.assertTrue(check(card([trade(5.0)]), "profit_factor")["ok"])
        self.assertFalse(check(card([]), "profit_factor")["ok"])

    def test_max_drawdown_boundary(self):
        just_over = card(equities=[10_000.0, 8_999.0])   # 10.01 %
        at = card(equities=[10_000.0, 9_000.0])          # 10.00 %
        under = card(equities=[10_000.0, 9_001.0])
        self.assertFalse(check(just_over, "max_drawdown")["ok"])
        self.assertTrue(check(at, "max_drawdown")["ok"])
        self.assertTrue(check(under, "max_drawdown")["ok"])

    def test_min_trades_boundary(self):
        self.assertFalse(check(card(self.many(99)), "min_trades")["ok"])
        self.assertTrue(check(card(self.many(100)), "min_trades")["ok"])
        self.assertTrue(check(card(self.many(101)), "min_trades")["ok"])

    def test_walk_forward_folds_needs_strictly_more_than_half(self):
        self.assertFalse(check(card(fold_net=[1, 1, -1, -1]), "walk_forward_folds")["ok"])   # exactly half
        self.assertTrue(check(card(fold_net=[1, 1, 1, -1]), "walk_forward_folds")["ok"])
        self.assertFalse(check(card(fold_net=[1, 0, -1]), "walk_forward_folds")["ok"])       # 0 is not positive
        self.assertFalse(check(card(fold_net=[]), "walk_forward_folds")["ok"])
        self.assertTrue(check(card(fold_net=[1, 1, 0]), "walk_forward_folds")["ok"])        # 2/3 > 0.5

    def test_passes_only_when_every_check_is_ok(self):
        trades = self.many(120, win=10.0, loss=-5.0)
        equities, value = [10_000.0], 10_000.0
        for item in trades:  # interleave-free: all wins first, so drawdown stays small
            value += item["net_pnl"]
            equities.append(value)
        good = card(trades, equities=equities, fold_net=[5, 5, 5, -1])
        self.assertTrue(good["passed"], good["checks"])
        bad = card(trades, equities=equities, fold_net=[5, 5, -1, -1])
        self.assertFalse(bad["passed"])


class GateConfigTests(unittest.TestCase):
    def test_merge_overrides_and_validation(self):
        gate = merge_gate({"min_trades": 50, "min_profit_factor": 1.5})
        self.assertEqual((gate.min_trades, gate.min_profit_factor), (50, 1.5))
        self.assertEqual(gate.max_drawdown_pct, 10.0)
        self.assertIs(merge_gate(None), DEFAULT_GATE)
        self.assertEqual(merge_gate({"min_trades": 100.0}).min_trades, 100)
        for bad in ({"min_profit_factor": 0.9}, {"max_drawdown_pct": 60}, {"min_trades": 5},
                    {"min_trades": 10.5}, {"min_positive_fold_fraction": 1.0}, {"surprise": 1},
                    {"require_net_after_tax_positive": 1}, {"min_profit_factor": math.nan},
                    {"min_profit_factor": True}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                merge_gate(bad)
        with self.assertRaises(ValueError):
            merge_gate([1])

    def test_round_trip_and_payload(self):
        gate = GateConfig.from_dict({"max_drawdown_pct": 15})
        self.assertEqual(GateConfig.from_dict(gate.to_dict()), gate)
        self.assertEqual(gate.validated(), gate)
        payload = scorecard.gate_payload(gate)
        self.assertEqual(payload["pass_bar"]["max_drawdown_pct"], 15.0)
        self.assertEqual(payload["defaults"], DEFAULT_GATE.to_dict())
        self.assertEqual(payload["tax_rate"], 0.35)

    def test_scorecard_accepts_gate_dict_and_rejects_bad_tax(self):
        result = card(gate={"min_trades": 10})
        self.assertEqual(result["gate"]["min_trades"], 10)
        with self.assertRaises(ValueError):
            card(tax_rate=0.9)


if __name__ == "__main__":
    unittest.main()
