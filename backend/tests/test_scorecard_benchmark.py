"""Buy-and-hold benchmark context on scorecards: exact math, tax on a gain only, one cost per side, time in
market, re-taxing on read, older scorecards without a benchmark, and that the pass bar is untouched. Offline."""
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from backend import recommend, sweep
from backend.database import migrate_database
from backend.scorecard import DEFAULT_GATE, buy_hold_benchmark, buy_hold_core, evaluate_checks, time_in_market
from backend.tests.test_recommend import make_card, sweep_result
from backend.tests.test_sweep import PLANTED, run as run_planted

PROFILE = {"half_spread_bps": 1.0, "slippage_bps": 1.0, "min_half_spread": 0.005}


def bars(rows):
    """rows: (open, close) per daily session, stamped at 14:30Z on consecutive weekdays from 2025-01-06."""
    out, day = [], datetime(2025, 1, 6, 14, 30, tzinfo=UTC)
    for o, c in rows:
        while day.weekday() >= 5:
            day += timedelta(days=1)
        out.append({"timestamp": day.strftime("%Y-%m-%dT%H:%M:%SZ"), "open": o, "high": max(o, c), "low": min(o, c),
                    "close": c})
        day += timedelta(days=1)
    return out


SERIES = bars([(100, 110), (110, 88), (88, 95), (95, 120)])


def trade(entry, exit_):
    return {"entry_time": SERIES[entry]["timestamp"], "exit_time": SERIES[exit_]["timestamp"], "net_pnl": 1.0}


class MathTests(unittest.TestCase):
    def test_exact_buy_and_hold_with_one_cost_each_side(self):
        core = buy_hold_core(SERIES, 10_000.0, PROFILE)
        entry_fill = 100 + 0.01 + 0.01                     # half-spread 1 bp ($0.01 > $0.005 floor) + 1 bp slip
        exit_fill = 120 - 0.012 - 0.012
        shares = 10_000 / entry_fill
        self.assertAlmostEqual(core["entry_fill"], 100.02, places=9)
        self.assertAlmostEqual(core["exit_fill"], 119.976, places=9)
        self.assertAlmostEqual(core["buy_hold_net_pnl"], shares * exit_fill - 10_000, places=5)
        self.assertAlmostEqual(core["buy_hold_return_pct"], (exit_fill / entry_fill - 1) * 100, places=9)
        self.assertAlmostEqual(core["buy_hold_return_pct"], 19.95201, places=4)
        self.assertAlmostEqual(core["round_trip_cost"], shares * (0.02 + 0.024), places=5)
        # Marks at closes 110 -> 88: drawdown from the 110 mark.
        self.assertAlmostEqual(core["buy_hold_max_drawdown_pct"], 20.0, places=9)

    def test_penny_floor_applies_to_cheap_shares(self):
        core = buy_hold_core(bars([(10, 10), (10, 10)]), 1_000.0,
                             {"half_spread_bps": 0.4, "slippage_bps": 1.0, "min_half_spread": 0.005})
        self.assertAlmostEqual(core["entry_fill"], 10 + 0.005 + 0.001, places=9)
        self.assertAlmostEqual(core["exit_fill"], 10 - 0.005 - 0.001, places=9)

    def test_tax_on_gain_only_and_comparison_fields(self):
        b = buy_hold_benchmark(symbol="AAPL", horizon="swing", oos_bars=SERIES, oos_trades=[trade(0, 1)],
                               starting_equity=10_000.0, cost_profile=PROFILE, strategy_net_after_tax=650.0,
                               tax_rate=0.35)
        self.assertAlmostEqual(b["buy_hold_after_tax_return_pct"], b["buy_hold_return_pct"] * 0.65, places=9)
        self.assertEqual(b["strategy_return_pct"], 6.5)
        self.assertEqual((b["bars_in_market"], b["time_in_market_pct"]), (2, 50.0))
        self.assertEqual(b["return_per_exposure_pct"], 13.0)
        self.assertFalse(b["beats_buy_hold"])
        self.assertEqual(b["summary"], "Holding AAPL over the same period returned +13.0% after tax; this rule "
                                       "returned +6.5% after tax, in the market 50% of the time (trails buy-and-hold).")
        self.assertEqual((b["start"], b["end"], b["oos_bars"]), (SERIES[0]["timestamp"], SERIES[-1]["timestamp"], 4))
        self.assertFalse(b["short_window"])

    def test_losing_benchmark_gets_no_tax_credit(self):
        falling = bars([(100, 90), (90, 80)])
        b = buy_hold_benchmark(symbol="TST", horizon="scalp", oos_bars=falling, oos_trades=[],
                               starting_equity=10_000.0, cost_profile=PROFILE, strategy_net_after_tax=0.0)
        self.assertLess(b["buy_hold_return_pct"], 0)
        self.assertEqual(b["buy_hold_after_tax_return_pct"], b["buy_hold_return_pct"])
        self.assertTrue(b["beats_buy_hold"])                         # 0% beats a loss
        self.assertEqual((b["time_in_market_pct"], b["return_per_exposure_pct"]), (0.0, None))
        self.assertTrue(b["short_window"])
        self.assertIn("short window of 2 sessions", b["summary"])

    def test_time_in_market_counts_each_bar_once(self):
        # Trade A holds bars 0-1, trade B enters on bar 1 (A's exit bar) and holds to bar 3.
        held, pct = time_in_market(SERIES, [trade(0, 1), trade(1, 3)])
        self.assertEqual((held, pct), (4, 100.0))
        self.assertEqual(time_in_market(SERIES, [trade(2, 2)]), (1, 25.0))
        self.assertEqual(time_in_market([], []), (0, None))

    def test_empty_or_bad_series_has_no_benchmark(self):
        self.assertIsNone(buy_hold_benchmark(symbol="X", horizon="swing", oos_bars=[], oos_trades=[],
                                             starting_equity=10_000.0, cost_profile=PROFILE,
                                             strategy_net_after_tax=0.0))
        self.assertIsNone(buy_hold_core(bars([(0, 1)]), 10_000.0, PROFILE))


class SweepTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = run_planted(PLANTED, families={"swing": ("ema_cross",)}, max_exit_profiles=2)

    def test_benchmark_covers_exactly_the_oos_period(self):
        card = self.result["scorecards"][0]
        b = card["benchmark"]
        self.assertEqual((b["start"], b["end"]), (card["period"]["start"], card["period"]["end"]))
        detail = next(iter(self.result["details"].values()))
        tested = sum(1 for bar in PLANTED if card["period"]["start"] <= bar["timestamp"] <= card["period"]["end"])
        self.assertEqual(b["oos_bars"], tested)
        self.assertEqual(len(detail["folds"]), card["metrics"]["folds_total"])
        self.assertAlmostEqual(b["strategy_return_pct"], card["metrics"]["net_pnl_after_tax"] / 10_000 * 100)
        self.assertEqual(b["starting_equity"], 10_000.0)

    def test_benchmark_never_changes_the_pass_bar_or_ranking(self):
        card = self.result["scorecards"][0]
        self.assertEqual(card["passed"], all(c["ok"] for c in evaluate_checks(card["metrics"], DEFAULT_GATE)))
        self.assertEqual([c["name"] for c in card["checks"]], [c["name"] for c in evaluate_checks(card["metrics"],
                                                                                                   DEFAULT_GATE)])
        trailing = {**card, "benchmark": {**card["benchmark"], "beats_buy_hold": False}}
        self.assertEqual(sweep.rank([trailing], self.result["details"]), sweep.rank([card], self.result["details"]))

    def test_swing_notes_survivorship(self):
        self.assertIn(sweep.SURVIVORSHIP_NOTE, self.result["scorecards"][0]["notes"])


class RecommendTests(unittest.TestCase):
    def test_benchmark_is_carried_and_retaxed_and_old_cards_still_load(self):
        old = make_card("SPY")                                       # built without a benchmark
        self.assertIsNone(old["benchmark"])
        new = make_card("QQQ")
        new["benchmark"] = buy_hold_benchmark(symbol="QQQ", horizon="intraday", oos_bars=SERIES, oos_trades=[],
                                              starting_equity=10_000.0, cost_profile=PROFILE,
                                              strategy_net_after_tax=new["metrics"]["net_pnl_after_tax"])
        with TemporaryDirectory() as folder:
            db = Path(folder) / "primary.sqlite3"
            migrate_database(db)
            recommend.save_sweep(db, sweep_result([old, new]))
            for rate in (0.35, 0.0):
                payload = recommend.load_recommendations(db, "intraday", tax_rate=rate,
                                                         now=datetime(2026, 12, 16, 12, tzinfo=UTC))
                entries = {e["symbol"]: e for e in payload["items"] + payload["failing"]}
                self.assertIsNone(entries["SPY"]["benchmark"])
                b = entries["QQQ"]["benchmark"]
                self.assertEqual(b["tax_rate"], rate)
                self.assertAlmostEqual(b["buy_hold_after_tax_return_pct"], b["buy_hold_return_pct"] * (1 - rate))
                self.assertAlmostEqual(b["strategy_return_pct"],
                                       entries["QQQ"]["scorecard"]["metrics"]["net_pnl_after_tax"] / 100)
                self.assertEqual(entries["QQQ"]["scorecard"]["benchmark"], b)


if __name__ == "__main__":
    unittest.main()
