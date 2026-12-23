"""Prompt 87 A: backtest spread cap and cooldown, symbol-wide trials, the risk-matched SPY benchmark and evidence labels."""
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from backend import backtest, costs, recommend, risk, sweep
from backend.backtest import simulate_bars
from backend.database import migrate_database
from backend.tests.test_backtest_engine import bar, request, run_with_votes
from backend.tests.test_sweep import PLANTED, SMALL, daily

NOW = datetime(2026, 12, 16, tzinfo=UTC)


def quoted(minute, o, h, l, c, bps):
    half = c * bps / 20_000
    return bar(minute, o, h, l, c, bid=c - half, ask=c + half)


class MeasuredSpreadCapTests(unittest.TestCase):
    """A0-3: the scorecard engine refuses the same measured stock spreads the live gate refuses."""

    def bars(self, first_bps, later_bps=9):
        return [quoted(i, 100, 100.4, 99.8, 100, first_bps if i == 0 else later_bps) for i in range(8)]

    def test_intraday_crossover_enters_at_9_bps_and_is_refused_at_15_bps(self):
        votes = [1, 0, 0, 0, 0, 0, 0, 0]          # one crossover, same bars and sizing
        req = request(horizon="intraday", exec_delay_ms=0)
        narrow = run_with_votes(self.bars(9), votes, req)
        wide = run_with_votes(self.bars(15), votes, req)
        self.assertEqual(len(narrow["trades"]), 1)
        self.assertEqual(narrow["entry_quotes"], {"recorded": 1, "assumed": 0, "refused": 0})
        self.assertEqual(wide["trades"], [])
        self.assertEqual(wide["entry_quotes"], {"recorded": 0, "assumed": 0, "refused": 1})
        self.assertIn("15.0 bp", wide["skipped"][0]["reason"])
        self.assertIn("10 bp", wide["skipped"][0]["reason"])

    def test_the_cap_is_the_live_horizon_cap(self):
        votes = [1, 0, 0, 0, 0, 0, 0, 0]
        for horizon, bps, enters in (("scalp", 4, True), ("scalp", 9, False), ("swing", 15, True), ("swing", 30, False)):
            with self.subTest(horizon=horizon, bps=bps):
                self.assertEqual(bps / 10_000 <= risk.stock_limits_for(horizon).max_spread_pct, enters)
                result = run_with_votes(self.bars(bps), votes, request(horizon=horizon, exec_delay_ms=0))
                self.assertEqual(bool(result["trades"]), enters)

    def test_assumed_spreads_and_requests_without_a_horizon_are_not_refused(self):
        votes = [1, 0, 0, 0, 0, 0, 0, 0]
        plain = [bar(i, 100, 100.4, 99.8, 100) for i in range(8)]
        assumed = run_with_votes(plain, votes, request(horizon="intraday", exec_delay_ms=0))
        self.assertEqual(assumed["entry_quotes"], {"recorded": 0, "assumed": 1, "refused": 0})
        self.assertEqual(len(run_with_votes(self.bars(15), votes, request())["trades"]), 1)

    def test_scorecard_reports_how_many_entries_used_assumed_spreads(self):
        result = sweep.run_sweep(["TST"], ["swing"], bars_for=lambda s, h, i: PLANTED[:500], now=NOW, **SMALL)
        card = result["scorecards"][0]
        self.assertEqual(card["entry_quotes"], {"recorded": 0, "assumed": card["metrics"]["trades"], "refused": 0})
        self.assertTrue(any("assumed" in note and str(card["metrics"]["trades"]) in note for note in card["notes"]))


class CooldownTests(unittest.TestCase):
    """C13: the backtest re-enters no sooner than the live engine does."""

    def entries(self, plan, count=20, minutes=1):
        bars = [bar(i * minutes, 100, 100.1, 99.9, 100) for i in range(count)]
        bars[2] = bar(2 * minutes, 100, 100.1, 95, 96)       # stops the first trade inside bar 2
        votes = [1] * count
        req = request(interval_minutes=minutes, target_atr=0)
        result = simulate_bars(bars, req, dict(plan, primary="rsi", votes={"rsi": votes}, atrs=[1.0] * count))
        return [t["entry_time"] for t in result["trades"]], bars

    def test_default_engine_re_enters_at_the_next_open(self):
        entries, bars = self.entries({})
        self.assertEqual(entries[1], bars[3]["timestamp"])

    def test_cooldown_waits_one_bar_and_at_least_five_minutes(self):
        entries, bars = self.entries({"live_rules": True})
        # Exit inside bar 2 (09:32-09:33). The first signal bar may close at 09:38 (bar 7), so the entry is bar 8.
        self.assertEqual(entries[1], bars[8]["timestamp"])
        entries, bars = self.entries({"live_rules": True}, minutes=5)
        self.assertEqual(entries[1], bars[4]["timestamp"])   # one full 5m bar after the exit bar


def spy_from(day_equity, returns, start=500.0):
    """Daily SPY bars whose close-to-close returns over ``day_equity``'s sessions are ``returns``."""
    out, price = [], start
    for (day, _), change in zip(day_equity, returns):
        opened, price = price, price * (1 + change)
        out.append({"timestamp": f"{day}T14:30:00Z", "open": opened, "high": max(opened, price),
                    "low": min(opened, price), "close": price, "volume": 1e6, "bid": None, "ask": None})
    return out


def equity_path(returns, start=10_000.0):
    out, equity, day = [], start, datetime(2026, 1, 5, tzinfo=UTC).date()
    for change in returns:
        equity *= 1 + change
        out.append((day, equity))
        day += timedelta(days=1)
    return out


class SpyBenchmarkTests(unittest.TestCase):
    """D5: the strategy must beat SPY scaled to the same daily volatility over the same out-of-sample sessions."""

    STEADY = [0.002, -0.001] * 20

    def test_spy_is_scaled_to_the_strategys_volatility(self):
        path = equity_path(self.STEADY)
        spy = spy_from(path, [2 * r for r in self.STEADY])     # twice the risk, same shape: matched it is identical
        block = sweep.spy_benchmark(path, 10_000.0, spy)
        self.assertEqual((block["status"], block["sessions"]), ("ok", 40))
        self.assertAlmostEqual(block["scale"], 0.5, places=6)
        self.assertAlmostEqual(block["net_pnl"], path[-1][1] - 10_000, places=4)
        self.assertFalse(block["beats"])                       # equal is not better

    def test_a_higher_raw_return_loses_when_it_only_took_more_risk(self):
        path = equity_path([4 * r - 0.0004 for r in self.STEADY])
        spy = spy_from(path, self.STEADY)
        block = sweep.spy_benchmark(path, 10_000.0, spy)
        self.assertGreater(block["strategy_net_pnl"], block["unscaled_net_pnl"])
        self.assertLess(block["strategy_net_pnl"], block["net_pnl"])
        self.assertFalse(block["beats"])
        better = sweep.spy_benchmark(equity_path([r + 0.001 for r in self.STEADY]), 10_000.0, spy)
        self.assertTrue(better["beats"])

    def test_missing_or_thin_spy_history_is_unavailable_never_a_pass(self):
        path = equity_path([0.003, -0.001] * 20)
        spy = spy_from(path, [0.0001, -0.0002] * 20)
        self.assertEqual(sweep.spy_benchmark(path, 10_000.0, spy)["status"], "ok")
        for bars in (None, [], spy[:30]):
            block = sweep.spy_benchmark(path, 10_000.0, bars)
            self.assertEqual((block["status"], block["beats"]), ("unavailable", None))
        flat = sweep.spy_benchmark(equity_path([0.0] * 40), 10_000.0, spy)
        self.assertEqual(flat["status"], "unavailable")

    def test_scorecards_store_the_benchmark_over_their_own_out_of_sample_sessions(self):
        spy = daily(500, False, seed=7)
        result = sweep.run_sweep(["TST"], ["swing"], now=NOW,
                                 bars_for=lambda s, h, i: spy if s == "SPY" else PLANTED[:500], **SMALL)
        card = result["scorecards"][0]
        block = card["spy_benchmark"]
        self.assertEqual((block["status"], block["sessions"]), ("ok", card["benchmark"]["oos_sessions"]))
        self.assertAlmostEqual(block["strategy_net_pnl"], card["metrics"]["net_pnl"], places=2)
        self.assertNotIn("SPY|swing|1d", result["loads"])

    def test_changed_spy_bars_rerun_a_checkpointed_unit(self):
        with TemporaryDirectory() as folder:
            path, calls, real = Path(folder) / "s.json", [], sweep.evaluate_series
            for seed in (7, 7, 8):
                spy = daily(400, False, seed=seed)
                with mock.patch.object(sweep, "evaluate_series",
                                       side_effect=lambda *a, **k: calls.append(1) or real(*a, **k)):
                    sweep.run_sweep(["TST"], ["swing"], now=NOW, checkpoint=path,
                                    bars_for=lambda s, h, i: spy if s == "SPY" else PLANTED[:400], **SMALL)
            self.assertEqual(len(calls), 2)


class EvidenceTests(unittest.TestCase):
    """D5: only results above the search hurdle that beat risk-matched SPY may activate by themselves."""

    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.db = Path(self.folder.name) / "e.sqlite3"
        migrate_database(self.db)

    def save(self, *cards, t_stats=None):
        from backend.tests.test_recommend import sweep_result
        result = sweep_result(list(cards))
        for index, detail in enumerate(result["details"].values()):
            if t_stats:
                detail["multiple_testing"] = {"t_stat": t_stats[index], "trials": 224}
        recommend.save_sweep(self.db, result)

    def load(self, horizon="intraday"):
        return recommend.load_recommendations(self.db, horizon, now=datetime(2026, 12, 16, 12, tzinfo=UTC))

    def test_trials_cover_every_horizon_and_family_of_the_symbol(self):
        declared = {h: sweep.trial_count(h, sweep.get_horizon(h).intervals) for h in ("scalp", "intraday", "swing")}
        self.assertEqual(sweep.symbol_trial_count(), sum(declared.values()))
        self.assertEqual(sweep.symbol_trial_count(None, {"swing": 10}), sum(declared.values()))   # partial sweeps hide nothing
        self.assertEqual(sweep.symbol_trial_count(None, {"swing": declared["swing"] + 7}), sum(declared.values()) + 7)

    def test_the_hurdle_uses_the_symbol_wide_count(self):
        from backend.tests.test_recommend import make_card
        horizon_bar, symbol_bar = sweep.expected_max_z(224), sweep.expected_max_z(sweep.symbol_trial_count())
        between = (horizon_bar + symbol_bar) / 2
        self.save(make_card("AAA"), make_card("BBB"), t_stats=[between, symbol_bar + 0.5])
        body = self.load()
        self.assertEqual([i["symbol"] for i in body["items"]], ["BBB", "AAA"])            # eligible first, both listed
        good, weak = body["items"]
        self.assertEqual((good["auto_eligible"], good["evidence"]), (True, "passes"))
        self.assertAlmostEqual(good["deflated_t"], 0.5, places=3)
        self.assertEqual((weak["auto_eligible"], weak["evidence"]), (False, recommend.WEAK))
        self.assertTrue(weak["scorecard"]["passed"])
        self.assertLess(weak["deflated_t"], 0)
        self.assertIn(str(sweep.symbol_trial_count()), weak["evidence_reasons"][0])

    def test_losing_to_risk_matched_spy_passes_the_base_bar_only(self):
        from backend.tests.test_recommend import make_card
        loses = dict(make_card("AAA"), spy_benchmark={"status": "ok", "beats": False, "net_pnl": 900.0})
        missing = dict(make_card("BBB"), spy_benchmark={"status": "unavailable", "beats": None, "reason": "No SPY."})
        self.save(loses, missing, t_stats=[9.0, 9.0])
        for item in self.load()["items"]:
            self.assertEqual((item["auto_eligible"], item["evidence"]), (False, recommend.WEAK))
            self.assertIn("SPY", item["evidence_reasons"][0])

    def test_cards_stored_before_the_new_fields_stay_visible_and_ask_for_a_refresh(self):
        from backend.tests.test_recommend import make_card
        old = make_card("AAA")
        old.pop("spy_benchmark", None)
        self.save(old, t_stats=[9.0])
        item, = self.load()["items"]
        self.assertEqual((item["auto_eligible"], item["evidence"]), (False, recommend.WEAK))
        self.assertIn("refresh", item["evidence_reasons"][0].lower())
        self.assertTrue(any("base bar only" in note for note in self.load()["notes"]))
        self.assertEqual(recommend.gate_evidence(self.db, "AAA", "intraday", "ema_cross")["status"], "weak")

    def test_failing_cards_keep_their_own_label(self):
        from backend.tests.test_recommend import make_card
        self.save(make_card("AAA", win=5.0, loss=-10.0), t_stats=[9.0])
        item, = self.load()["failing"]
        self.assertEqual((item["auto_eligible"], item["evidence"]), (False, "fails"))


class RefreshCostTests(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_charges_the_calibrated_spread(self):
        seen = {}

        async def runner(symbols, horizons, **options):
            seen.update(options)
            raise ValueError("stop here")
        with TemporaryDirectory() as folder:
            db = Path(folder) / "r.sqlite3"
            migrate_database(db)
            registry = recommend.RefreshRegistry()
            with mock.patch.object(sweep, "run_sweep_async", runner):
                registry.start(db, {"symbols": ["AAPL"], "horizons": ["swing"], "fetch": False})
                await next(iter(registry.tasks.values()))
        self.assertEqual(seen["cost_mode"], "measured")


if __name__ == "__main__":
    unittest.main()
