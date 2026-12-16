"""Flat after-tax rule: tax = rate x max(0, net of the period); losses offset gains; no credit."""
import math
import unittest

from backend import backtest, tax
from backend.tests.test_backtest_engine import request, synthetic


class AfterTaxRuleTests(unittest.TestCase):
    def test_all_losses_pay_no_tax_and_get_no_credit(self):
        result = tax.after_tax([-100.0, -50.0, -0.01])
        self.assertAlmostEqual(result["net"], -150.01)
        self.assertEqual(result["tax"], 0.0)
        self.assertAlmostEqual(result["after_tax"], -150.01)

    def test_mixed_losses_offset_gains_inside_the_period(self):
        result = tax.after_tax([300.0, -100.0, 50.0], 0.35)
        self.assertAlmostEqual(result["net"], 250.0)
        self.assertAlmostEqual(result["tax"], 87.5)
        self.assertAlmostEqual(result["after_tax"], 162.5)

    def test_exactly_zero_net_pays_no_tax(self):
        result = tax.after_tax([100.0, -100.0])
        self.assertEqual(result, {"net": 0.0, "tax": 0.0, "after_tax": 0.0})
        self.assertEqual(tax.after_tax([]), {"net": 0.0, "tax": 0.0, "after_tax": 0.0})

    def test_default_rate_is_35_percent(self):
        self.assertEqual(tax.DEFAULT_TAX_RATE, 0.35)
        self.assertAlmostEqual(tax.after_tax([1000.0])["tax"], 350.0)

    def test_rate_bounds_are_validated(self):
        self.assertEqual(tax.validate_rate(0), 0.0)
        self.assertEqual(tax.validate_rate(0.8), 0.8)
        for bad in (-0.01, 0.81, math.nan, math.inf, True, "0.35", None):
            with self.subTest(rate=bad), self.assertRaises(ValueError):
                tax.after_tax([1.0], bad)

    def test_non_finite_pnls_are_rejected(self):
        with self.assertRaises(ValueError):
            tax.after_tax([1.0, math.nan])

    def test_per_fold_treats_each_fold_as_its_own_period(self):
        folds = tax.per_fold([[100.0], [-40.0], [10.0, -10.0]], 0.5)
        self.assertEqual([f["tax"] for f in folds], [50.0, 0.0, 0.0])

    def test_aggregate_oos_offsets_across_folds_and_reports_per_fold_sum(self):
        result = tax.aggregate_oos([[100.0], [-40.0]], 0.35)
        self.assertAlmostEqual(result["net"], 60.0)
        self.assertAlmostEqual(result["tax"], 21.0)
        self.assertAlmostEqual(result["after_tax"], 39.0)
        # Losing folds earn no credit fold by fold, so the per-fold view is never cheaper.
        self.assertAlmostEqual(result["per_fold_tax_sum"], 35.0)
        self.assertGreaterEqual(result["per_fold_tax_sum"], result["tax"])


class BacktestTaxTests(unittest.TestCase):
    def test_tax_rate_adds_after_tax_metrics_only_when_requested(self):
        bars = synthetic(390)
        plain = backtest.run_engine(bars, request(strategy="ema_cross"))
        self.assertNotIn("net_pnl_after_tax", plain["metrics"])
        taxed = backtest.run_engine(bars, request(strategy="ema_cross", tax_rate=0.35))
        expected = tax.after_tax([t["net_pnl"] for t in taxed["trades"]], 0.35)
        self.assertAlmostEqual(taxed["metrics"]["net_pnl_after_tax"], expected["after_tax"], places=5)
        self.assertAlmostEqual(taxed["metrics"]["tax"], expected["tax"], places=5)
        self.assertEqual(taxed["metrics"]["net_pnl"], plain["metrics"]["net_pnl"])

    def test_request_rejects_tax_rate_out_of_bounds(self):
        with self.assertRaises(ValueError):
            request(tax_rate=0.9)


if __name__ == "__main__":
    unittest.main()
