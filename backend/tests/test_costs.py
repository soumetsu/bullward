"""Per-symbol cost profiles (backend/costs.py) and how the sweep records and hashes them. Offline."""
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from backend import costs, horizons, recommend, sweep
from backend.database import migrate_database
from backend.tests.test_sweep import PLANTED, SMALL

NOW = datetime(2026, 12, 17, 18, 0, tzinfo=UTC)


def calibration(measured_at="2026-12-17T16:00:00Z", regular=True, **symbols):
    return {"measured_at": measured_at, "regular_hours_only": regular,
            "symbols": {name: {"half_spread_bps_p75": value, "samples": count}
                        for name, (value, count) in symbols.items()}}


class TableTests(unittest.TestCase):
    def test_default_table_values_and_unchanged_slippage(self):
        expected = {"SPY": 0.4, "QQQ": 0.4, "AAPL": 0.6, "MSFT": 0.6, "NVDA": 0.7, "TSLA": 1.0}
        for symbol, half in expected.items():
            with self.subTest(symbol=symbol):
                profile = costs.profile_for(symbol.lower())
                self.assertEqual((profile.symbol, profile.half_spread_bps, profile.slippage_bps,
                                  profile.min_half_spread, profile.source), (symbol, half, 1.0, 0.005, "default"))
        other = costs.profile_for("IWM")
        self.assertEqual((other.half_spread_bps, other.slippage_bps, other.source), (1.0, 1.0, "default"))
        self.assertIn("Not in the calibrated table", other.note)

    def test_calibration_is_slight_and_never_below_the_penny_floor(self):
        for symbol, half in costs.DEFAULT_HALF_SPREAD_BPS.items():
            self.assertGreaterEqual(half, 0.4, symbol)        # "slight": no table value below 0.4 bp
            self.assertLessEqual(half, costs.FLAT_HALF_SPREAD_BPS, symbol)
        self.assertEqual(costs.MIN_HALF_SPREAD, 0.005)
        self.assertEqual(costs.SLIPPAGE_BPS, 1.0)

    def test_flat_mode_reproduces_the_old_costs(self):
        for symbol in ("SPY", "TSLA", "IWM"):
            profile = costs.profile_for(symbol, "flat")
            self.assertEqual(profile.request_fields(), {"half_spread_bps": 1.0, "slippage_bps": 1.0,
                                                        "min_half_spread": 0.005})
            self.assertEqual(profile.source, "flat")

    def test_unknown_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            costs.profile_for("SPY", "cheap")

    def test_label(self):
        self.assertEqual(costs.profile_for("SPY").label(), "SPY half-spread 0.4 bp + slippage 1 bp (default table)")


class MeasuredTests(unittest.TestCase):
    def test_fresh_measurement_uses_p75(self):
        data = calibration(SPY=(0.21, 240))
        profile = costs.profile_for("SPY", "measured", calibration=data, now=NOW)
        self.assertEqual((profile.half_spread_bps, profile.slippage_bps, profile.source, profile.sample_count),
                         (0.21, 1.0, "measured", 240))
        self.assertEqual(profile.measured_at, "2026-12-17T16:00:00Z")

    def test_missing_stale_thin_or_off_hours_falls_back_to_the_table(self):
        cases = {
            "missing file": None,
            "stale": calibration("2026-10-01T16:00:00Z", SPY=(0.2, 240)),
            "too few samples": calibration(SPY=(0.2, 5)),
            "symbol absent": calibration(QQQ=(0.2, 240)),
            "bad value": calibration(SPY=(float("nan"), 240)),
            "plumbing test": calibration(regular=False, SPY=(0.2, 240)),
        }
        for name, data in cases.items():
            with self.subTest(case=name):
                profile = costs.measured_profile("SPY", data, now=NOW)
                self.assertEqual((profile.source, profile.half_spread_bps), ("default", 0.4))
                self.assertTrue(profile.note)

    def test_tampered_or_malformed_values_fall_back(self):
        """Review fix 2: a future date never expires, and zero/negative/non-finite/tiny values must not cut costs."""
        cases = {
            "future date": calibration("2027-06-01T00:00:00Z", SPY=(0.2, 240)),
            "zero": calibration(SPY=(0.0, 240)),
            "negative": calibration(SPY=(-0.3, 240)),
            "nan": calibration(SPY=(float("nan"), 240)),
            "inf": calibration(SPY=(float("inf"), 240)),
            "tiny": calibration(SPY=(0.09, 240)),              # below 25% of the 0.4 bp table value
            "symbols not a dict": {"measured_at": "2026-12-17T16:00:00Z", "regular_hours_only": True, "symbols": []},
        }
        for name, data in cases.items():
            with self.subTest(case=name):
                profile = costs.measured_profile("SPY", data, now=NOW)
                self.assertEqual((profile.source, profile.half_spread_bps), ("default", 0.4))
                self.assertTrue(profile.note)
        self.assertIn("future", costs.measured_profile("SPY", cases["future date"], now=NOW).note)
        self.assertIn("sanity floor", costs.measured_profile("SPY", cases["tiny"], now=NOW).note)
        # An off-table symbol's floor is 25% of the flat 1.0 bp.
        self.assertEqual(costs.measured_profile("IWM", calibration(IWM=(0.2, 240)), now=NOW).source, "default")

    def test_valid_values_at_the_edges_are_used(self):
        at_floor = costs.measured_profile("SPY", calibration(SPY=(0.1, 240)), now=NOW)
        self.assertEqual((at_floor.source, at_floor.half_spread_bps), ("measured", 0.1))
        slight_skew = costs.measured_profile("SPY", calibration("2026-12-17T18:04:00Z", SPY=(0.3, 240)), now=NOW)
        self.assertEqual((slight_skew.source, slight_skew.half_spread_bps), ("measured", 0.3))
        above_table = costs.measured_profile("NVDA", calibration(NVDA=(1.4, 240)), now=NOW)
        self.assertEqual((above_table.source, above_table.half_spread_bps), ("measured", 1.4))

    def test_loader_reads_the_file_and_tolerates_garbage(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "spread_calibration.json"
            self.assertIsNone(costs.load_calibration(path))
            path.write_text("not json", encoding="utf-8")
            self.assertIsNone(costs.load_calibration(path))
            path.write_text(json.dumps(calibration(NVDA=(0.33, 120))), encoding="utf-8")
            profiles = costs.resolve_profiles(["NVDA", "TSLA"], "measured", calibration_path=path, now=NOW)
            self.assertEqual(profiles["NVDA"].source, "measured")
            self.assertEqual(profiles["TSLA"].source, "default")

    def test_overrides_are_recorded(self):
        profile = costs.apply_overrides(costs.profile_for("SPY"), {"half_spread_bps": 2.5})
        self.assertEqual((profile.half_spread_bps, profile.slippage_bps, profile.source), (2.5, 1.0, "override"))
        self.assertIs(costs.apply_overrides(costs.profile_for("SPY"), {"risk_pct": 0.01}).source, "default")
        self.assertIs(costs.apply_overrides(profile, {"half_spread_bps": 2.5}), profile)       # idempotent

    def test_sweep_records_request_overrides(self):
        result = run("SPY", "default", request_overrides={"half_spread_bps": 2.0})
        card = result["scorecards"][0]
        self.assertEqual((card["cost_profile"]["half_spread_bps"], card["cost_profile"]["source"]), (2.0, "override"))
        self.assertEqual(result["config"]["cost_profiles"]["SPY"]["source"], "override")


class RequestWiringTests(unittest.TestCase):
    def test_horizon_request_takes_the_symbol_profile_unless_overridden(self):
        self.assertEqual(horizons.horizon_request("SPY", "swing", "1d").half_spread_bps, 0.4)
        self.assertEqual(horizons.horizon_request("NVDA", "scalp", "1m").half_spread_bps, 0.7)
        self.assertEqual(horizons.horizon_request("SPY", "swing", "1d", cost_mode="flat").half_spread_bps, 1.0)
        self.assertEqual(horizons.horizon_request("SPY", "swing", "1d", half_spread_bps=3.0).half_spread_bps, 3.0)
        req = horizons.horizon_request("SPY", "swing", "1d")
        self.assertEqual((req.slippage_bps, req.min_half_spread), (1.0, 0.005))


def run(symbol, mode, **options):
    return sweep.run_sweep([symbol], ["swing"], bars_for=lambda s, h, i: PLANTED, now=NOW,
                           **{**SMALL, "families": {"swing": ("ema_cross",)}, "max_exit_profiles": 2,
                              "cost_mode": mode, **options})


class SweepCostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.default = run("SPY", "default")
        cls.flat = run("SPY", "flat")

    def test_scorecards_and_details_record_the_profile(self):
        card = self.default["scorecards"][0]
        self.assertEqual(card["cost_profile"]["half_spread_bps"], 0.4)
        self.assertEqual(card["cost_profile"]["source"], "default")
        self.assertEqual(self.flat["scorecards"][0]["cost_profile"]["half_spread_bps"], 1.0)
        detail = next(iter(self.default["details"].values()))
        self.assertEqual(detail["cost_profile"], card["cost_profile"])
        self.assertEqual(self.default["cost_mode"], "default")
        self.assertEqual(self.default["cost_profiles"]["SPY"]["half_spread_bps"], 0.4)

    def test_config_hash_includes_the_cost_mode(self):
        self.assertNotEqual(self.default["config_hash"], self.flat["config_hash"])
        self.assertEqual(self.default["config"]["cost_mode"], "default")
        self.assertEqual(self.flat["config"]["cost_profiles"]["SPY"]["half_spread_bps"], 1.0)
        # Same bars, same mode: same hash (deterministic).
        self.assertEqual(run("SPY", "default")["config_hash"], self.default["config_hash"])

    def test_engine_charges_the_profile_spread(self):
        from backend.backtest import simulate_bars
        bars = PLANTED[:400]
        runs = {mode: simulate_bars(bars, horizons.horizon_request("SPY", "swing", "1d", cost_mode=mode))
                for mode in ("default", "flat")}
        trades = {mode: len(run["trades"]) for mode, run in runs.items()}
        self.assertGreater(trades["flat"], 5)
        self.assertEqual(trades["default"], trades["flat"])
        spread = {mode: run["totals"]["spread_cost"] for mode, run in runs.items()}
        slip = {mode: run["totals"]["slippage_cost"] for mode, run in runs.items()}
        # 0.4 bp vs 1.0 bp half-spread. These prices sit near $100-$130, where 0.4 bp ($0.004-$0.005) meets the
        # $0.005 penny floor, so the calibrated spread is between 40% and 50% of the flat one, never below 40%.
        ratio = spread["default"] / spread["flat"]
        self.assertGreaterEqual(ratio, 0.4)
        self.assertLess(ratio, 0.55)
        self.assertAlmostEqual(slip["default"] / slip["flat"], 1.0, delta=0.02)

    def test_checkpoints_of_different_modes_never_mix(self):
        with TemporaryDirectory() as folder:
            checkpoint = Path(folder) / "run.checkpoint.json"
            run("SPY", "flat", checkpoint=checkpoint)
            flat_hash = json.loads(checkpoint.read_text())["config_hash"]
            sweep.run_sweep(["SPY"], ["swing"], bars_for=lambda s, h, i: PLANTED, now=NOW,
                            checkpoint=checkpoint, **{**SMALL, "families": {"swing": ("ema_cross",)},
                                                      "max_exit_profiles": 2, "cost_mode": "default"})
            self.assertNotEqual(json.loads(checkpoint.read_text())["config_hash"], flat_hash)

    def test_results_table_lists_the_costs(self):
        text = sweep.results_table(self.default)
        self.assertIn("Costs assumed (default mode): SPY 0.4+1 bp (default)", text)

    def test_cli_checkpoint_name_carries_the_cost_mode(self):
        from scripts import run_sweep
        out = Path("x") / "sweep.json"
        self.assertNotEqual(run_sweep.checkpoint_path(out, "flat"), run_sweep.checkpoint_path(out, "default"))
        args = run_sweep.parse_args(["--out", "x.json", "--cost-profile", "flat"])
        self.assertEqual(args.cost_profile, "flat")
        self.assertEqual(run_sweep.parse_args(["--out", "x.json"]).cost_profile, "measured")   # H3 default

    def test_recommendations_carry_the_cost_profile(self):
        with TemporaryDirectory() as folder:
            db = Path(folder) / "primary.sqlite3"
            migrate_database(db)
            recommend.save_sweep(db, self.default, now=NOW)
            payload = recommend.load_recommendations(db, "swing", now=NOW + timedelta(hours=1))
            entries = payload["items"] + payload["failing"]
            self.assertTrue(entries)
            for entry in entries:
                self.assertEqual(entry["cost_profile"]["half_spread_bps"], 0.4)
                self.assertEqual(entry["scorecard"]["cost_profile"]["source"], "default")
                self.assertIsNotNone(entry["data_depth"])


if __name__ == "__main__":
    unittest.main()
