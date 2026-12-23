"""Walk-forward sweep: planted edge passes, random walk does not, train-only selection, determinism,
resume, the CLI on a synthetic cache, and scorecard grounding for the Tier 2 picker (mocked model)."""
import asyncio
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, date, datetime, time as dtime, timedelta
import io
import json
import multiprocessing
import os
from pathlib import Path
import random
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest import mock

from backend import history, strategy_picker, sweep
from backend.database import migrate_database
from backend.horizons import FoldSpec
from backend.tests.test_backtest_engine import request
from backend.timeframes import EASTERN, session_bounds

FOLDS = {"1d": FoldSpec(120, 60)}
SMALL = dict(fold_overrides=FOLDS, max_folds=24, families={"swing": ("ema_cross", "macd")}, max_exit_profiles=4)


def daily(count, planted, seed=1, start=date(2012, 1, 3)):
    """Daily engine bars. planted: 5 sessions up 1.5%, 5 down 1.4% (+ small noise). Else a random walk."""
    rng = random.Random(seed)
    out, day, price, index = [], start, 100.0, 0
    while len(out) < count:
        bounds = session_bounds(day)
        day += timedelta(days=1)
        if not bounds:
            continue
        if planted:
            change = (0.015 if index % 10 < 5 else -0.014) + rng.gauss(0, 0.002)
        else:
            change = rng.gauss(0, 0.012)
        o, c = price, price * (1 + change)
        h, l = max(o, c) * (1 + abs(rng.gauss(0, 0.002))), min(o, c) * (1 - abs(rng.gauss(0, 0.002)))
        out.append({"timestamp": bounds[0].strftime("%Y-%m-%dT%H:%M:%SZ"), "open": o, "high": h, "low": l,
                    "close": c, "volume": 1e6, "bid": None, "ask": None})
        price, index = c, index + 1
    return out


PLANTED = daily(1200, True)
RANDOM = daily(1200, False)


def run(bars, **options):
    return sweep.run_sweep(["TST"], ["swing"], bars_for=lambda s, h, i: bars,
                           now=datetime(2026, 12, 16, tzinfo=UTC), **{**SMALL, **options})


class OwnProcessTests(unittest.TestCase):
    """The calculation holds the interpreter for minutes, so inside the app it has a process of its own."""

    async def patched(self, folder, **options):
        async def load_bars(*_args, **_options):
            return {"bars": PLANTED, "status": "ok", "message": "", "source": "schwab", "start": None, "end": None,
                    "depth_limited": False}
        db = Path(folder) / "db.sqlite3"
        migrate_database(db)
        with mock.patch.object(sweep.horizon_mod, "load_bars", load_bars):
            return await sweep.run_sweep_async(["TST"], ["swing"], db_path=db, now=datetime(2026, 12, 16, tzinfo=UTC),
                                               **{**SMALL, **options})

    def assert_no_process_left(self):
        deadline = time.monotonic() + 5
        while multiprocessing.active_children() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(multiprocessing.active_children(), [])

    def test_the_app_calculates_nothing_itself_and_gets_the_same_results(self):
        expected = run(PLANTED)
        units = []
        with TemporaryDirectory() as folder, mock.patch.object(sweep, "simulate_bars", side_effect=AssertionError("in the app")):
            result = asyncio.run(self.patched(folder, progress=lambda unit, _results: units.append(unit)))
        self.assertEqual(result["scorecards"], expected["scorecards"])
        self.assertEqual(result["details"], expected["details"])
        self.assertEqual(units, ["TST|swing"])
        self.assert_no_process_left()

    def test_a_cancelled_sweep_ends_its_process(self):
        async def cancelled(folder):
            task = asyncio.create_task(self.patched(folder))
            for _ in range(200):
                if multiprocessing.active_children():
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(multiprocessing.active_children())
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        with TemporaryDirectory() as folder:
            asyncio.run(cancelled(folder))
        self.assert_no_process_left()

    @unittest.skipIf(os.name == "nt", "looks a process up by its POSIX id")
    def test_an_app_that_is_killed_leaves_no_process_behind(self):
        app = """if __name__ == "__main__":
    import os
    from concurrent.futures import ProcessPoolExecutor
    from multiprocessing import get_context
    from backend import sweep
    pool = ProcessPoolExecutor(1, mp_context=get_context("spawn"), initializer=sweep._step_back)
    print(pool.submit(os.getpid).result(), flush=True)
    os._exit(1)"""
        with TemporaryDirectory() as folder:
            script = Path(folder) / "app.py"
            script.write_text(app)
            env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(Path(sweep.__file__).parents[1]), *sys.path])}
            done = subprocess.run([sys.executable, "-B", str(script)], env=env, capture_output=True, text=True, timeout=60)
        process = int(done.stdout)
        with self.assertRaises(ProcessLookupError):
            for _ in range(250):
                os.kill(process, 0)
                time.sleep(0.02)


class SweepOutcomeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.planted = run(PLANTED)
        cls.random = run(RANDOM)

    def card(self, result, strategy):
        return next(c for c in result["scorecards"] if c["strategy"] == strategy)

    def test_planted_edge_passes_the_default_bar(self):
        card = self.card(self.planted, "ema_cross")
        self.assertTrue(card["passed"], card["checks"])
        self.assertEqual(card["gate"]["min_trades"], 100)
        self.assertGreaterEqual(card["metrics"]["trades"], 100)
        self.assertFalse(self.planted["summary"]["none_pass"])
        self.assertEqual(self.planted["summary"]["ranked"][0]["strategy"], "ema_cross")
        self.assertEqual(self.planted["summary"]["ranked"][0]["rank"], 1)

    def test_random_walk_passes_nothing_and_says_so(self):
        self.assertTrue(self.random["summary"]["none_pass"])
        self.assertEqual(self.random["summary"]["ranked"], [])
        self.assertIn("None of the 2 strategy results passed", self.random["summary"]["message"])
        self.assertTrue(all(not c["passed"] for c in self.random["scorecards"]))

    def test_trials_and_haircut_are_reported(self):
        expected = sweep.trial_count("swing", ["1d"], ("ema_cross", "macd"), max_exit_profiles=4)
        self.assertEqual(expected, 2 * 2 * 4)
        for card in self.planted["scorecards"]:
            self.assertEqual(card["metrics"]["trials"], expected)
            self.assertTrue(any("Multiple testing" in note for note in card["notes"]))
        detail = self.planted["details"]["TST|swing|1d|ema_cross"]
        self.assertEqual(detail["multiple_testing"]["trials"], expected)
        self.assertEqual(len(detail["folds"]), self.planted["scorecards"][0]["metrics"]["folds_total"])

    def test_scorecards_use_out_of_sample_windows_only(self):
        card = self.card(self.planted, "ema_cross")
        folds = self.planted["details"]["TST|swing|1d|ema_cross"]["folds"]
        self.assertEqual(card["period"], {"start": folds[0]["test_start"], "end": folds[-1]["test_end"]})
        self.assertGreater(card["period"]["start"], PLANTED[119]["timestamp"])  # first 120 sessions train only
        for fold in folds:
            self.assertLess(fold["train_end"], fold["test_start"])

    def test_sweep_is_deterministic(self):
        again = run(PLANTED)
        self.assertEqual(json.dumps(again["scorecards"], sort_keys=True),
                         json.dumps(self.planted["scorecards"], sort_keys=True))
        self.assertEqual(again["details"], self.planted["details"])


class SelectionTests(unittest.TestCase):
    def test_candidate_choice_depends_on_train_segment_only(self):
        bars = PLANTED[:600]
        base = sweep.evaluate_series("TST", "swing", "1d", bars, families=("ema_cross",), fold_spec=FoldSpec(120, 60),
                                     max_exit_profiles=4, max_folds=24)
        folds = base[0]["detail"]["folds"]
        last_test_start = next(i for i, b in enumerate(bars) if b["timestamp"] == folds[-1]["test_start"])
        # Rewrite only the last fold's test window: every train choice must stay the same and so must
        # earlier folds' out-of-sample results.
        changed = bars[:last_test_start] + [{**b, "open": b["open"] * 0.9, "high": b["high"] * 0.9,
                                             "low": b["low"] * 0.85, "close": b["close"] * 0.85}
                                            for b in bars[last_test_start:]]
        other = sweep.evaluate_series("TST", "swing", "1d", changed, families=("ema_cross",),
                                      fold_spec=FoldSpec(120, 60), max_exit_profiles=4, max_folds=24)
        new_folds = other[0]["detail"]["folds"]
        self.assertEqual([(f["variant"], f["profile_index"]) for f in folds],
                         [(f["variant"], f["profile_index"]) for f in new_folds])
        self.assertEqual([f["test_net_pnl"] for f in folds[:-1]], [f["test_net_pnl"] for f in new_folds[:-1]])
        self.assertNotEqual(folds[-1]["test_net_pnl"], new_folds[-1]["test_net_pnl"])

    def test_candidates_are_bounded_and_keep_the_default_profile(self):
        from backend import exits
        items = sweep.candidates_for("ema_cross", "intraday")
        self.assertLessEqual(len(items), sweep.MAX_CANDIDATES_PER_FAMILY)
        self.assertEqual(items[0]["exit_profile"], exits.default_profile("intraday").to_dict())
        self.assertEqual(len(sweep.exit_profiles("swing", 4)), 4)
        self.assertEqual(len(sweep.candidates_for("rsi", "swing", max_candidates=3)), 3)
        with self.assertRaises(ValueError):
            sweep.candidates_for("nope", "swing")

    def test_expected_max_grows_with_trials(self):
        values = [sweep.expected_max_z(n) for n in (1, 2, 10, 100, 1000)]
        self.assertEqual(values[0], 0.0)
        self.assertEqual(values, sorted(values))
        mt = sweep.multiple_testing([1.0, 2.0, -0.5, 1.5], 50)
        self.assertLess(mt["deflated_t"], mt["t_stat"])
        self.assertGreaterEqual(mt["p_bonferroni"], mt["p_value"])

    def test_short_history_gives_an_honest_failing_card(self):
        result = run(PLANTED[:100])
        card = result["scorecards"][0]
        self.assertFalse(card["passed"])
        self.assertEqual(card["metrics"]["trades"], 0)
        self.assertTrue(any("Not enough history" in note for note in card["notes"]))
        self.assertTrue(result["summary"]["none_pass"])

    def test_bad_interval_for_horizon_is_rejected(self):
        with self.assertRaises(ValueError):
            sweep.run_sweep(["TST"], ["swing"], bars_for=lambda *a: [], intervals={"swing": ["5m"]})


class ResumeTests(unittest.TestCase):
    def test_checkpoint_skips_finished_units_and_reruns_when_bars_change(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "sweep.checkpoint.json"
            bars = PLANTED[:400]
            first = run(bars, checkpoint=path)
            self.assertTrue(path.exists())
            with mock.patch.object(sweep, "evaluate_series", side_effect=AssertionError("recomputed")):
                resumed = run(bars, checkpoint=path)
            self.assertEqual(resumed["scorecards"], first["scorecards"])
            calls = []
            real = sweep.evaluate_series

            def spy(*args, **kwargs):
                calls.append(args[:3])
                return real(*args, **kwargs)
            with mock.patch.object(sweep, "evaluate_series", side_effect=spy):
                run(PLANTED[:420], checkpoint=path)
            self.assertEqual(calls, [("TST", "swing", "1d")])


def store_daily(db, symbol, bars):
    rows = []
    for item in bars:
        day = datetime.fromisoformat(item["timestamp"].replace("Z", "+00:00")).astimezone(EASTERN).date()
        ts = int(datetime.combine(day, dtime(0), EASTERN).timestamp() * 1000)
        rows.append({"symbol": symbol, "interval": "1d", "ts_ms": ts, "open": item["open"], "high": item["high"],
                     "low": item["low"], "close": item["close"], "volume": 1e6, "vwap": None, "trades": None,
                     "session": "regular", "source": "schwab", "adjusted": True})
    history.upsert_bars(db, rows)


class CliTests(unittest.TestCase):
    def test_cli_reads_the_local_cache_without_network_and_writes_json(self):
        from scripts import run_sweep
        with TemporaryDirectory() as folder:
            db = Path(folder) / "primary.sqlite3"
            migrate_database(db)
            bars = daily(700, True, start=date(2015, 1, 2))
            store_daily(db, "TST", bars)
            out = Path(folder) / "sweeps" / "test.json"
            stdout, stderr = io.StringIO(), io.StringIO()
            with mock.patch.object(history, "get_history", side_effect=AssertionError("network path used")), \
                    redirect_stdout(stdout), redirect_stderr(stderr):
                code = run_sweep.main(["--symbols", "TST", "--horizons", "swing", "--out", str(out), "--db", str(db),
                                       "--end", "2017-12-31", "--max-exit-profiles", "1", "--min-trades", "10",
                                       "--cost-profile", "default"])   # the CLI default is measured (H3)
            self.assertEqual(code, 0)
            data = json.loads(out.read_text())
            self.assertEqual(len(data["scorecards"]), len(sweep.HORIZON_FAMILIES["swing"]))
            self.assertEqual(data["pass_bar"]["min_trades"], 10)
            self.assertFalse(data["cli"]["fetch"])
            self.assertEqual(data["loads"]["TST|swing|1d"]["bars"], 700)
            self.assertTrue(out.with_suffix(".default.checkpoint.json").exists())
            self.assertEqual(data["cost_mode"], "default")
            self.assertEqual(data["cli"]["cost_profile"], "default")
            self.assertIn("Costs assumed (default mode): TST 1+1 bp (default)", text := stdout.getvalue())
            text = stdout.getvalue()
            self.assertIn("ema_cross", text)
            self.assertIn(data["summary"]["message"], text)

    def test_cli_rejects_bad_arguments(self):
        from scripts import run_sweep
        for argv in (["--horizons", "weekly", "--out", "x.json"], ["--min-profit-factor", "0.5", "--out", "x.json"],
                     ["--horizons", "swing", "--intervals", "5m", "--out", "x.json"]):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                run_sweep.parse_args(argv)


def scorecards():
    def card(strategy, passed, net, horizon="intraday", symbol="TEST"):
        return {"symbol": symbol, "horizon": horizon, "strategy": strategy, "interval": "1m", "passed": passed,
                "metrics": {"net_pnl_after_tax": net, "trades": 150},
                "checks": [{"name": "profit_factor", "ok": passed}]}
    return [card("macd", True, 500.0), card("rsi", False, 900.0), card("ema_cross", True, 50.0, symbol="OTHER"),
            card("RSI+EMA+VWAP", False, -10.0)]


class PickerGroundingTests(unittest.TestCase):
    def plan(self):
        return {"primary": "rsi", "settings": {"rsi": {}, "macd": {}},
                "candidates": [{"strategy": "rsi", "settings": {}}, {"strategy": "macd", "settings": {}}],
                "adjustments": []}

    def test_gate_moves_a_passing_candidate_first_and_never_flips_a_failure(self):
        plan = strategy_picker.apply_gate(self.plan(), scorecards(), request(strategy="ai"))
        self.assertEqual(plan["primary"], "macd")
        self.assertEqual([c["strategy"] for c in plan["candidates"]], ["macd", "rsi"])
        self.assertIs(plan["candidates"][1]["scorecard_passed"], False)
        self.assertTrue(plan["gate"]["primary_passed"])
        self.assertEqual(plan["gate"]["passing_strategies"], ["macd"])  # OTHER's ema_cross is not this symbol
        self.assertTrue(plan["adjustments"])

    def test_no_passing_scorecard_is_stated_plainly(self):
        failing = [c for c in scorecards() if not c["passed"]]
        plan = strategy_picker.apply_gate(self.plan(), failing, request(strategy="ai"))
        self.assertTrue(plan["gate"]["none_pass"])
        self.assertFalse(plan["gate"]["primary_passed"])
        self.assertIn("No strategy passed", plan["gate"]["note"])
        self.assertEqual(plan["primary"], "rsi")

    def test_horizon_filter_and_grounding_rows(self):
        req = request(strategy="ai", horizon="swing")
        self.assertEqual(strategy_picker.scorecard_index(scorecards(), req), {})
        grounding = strategy_picker.scorecard_grounding(scorecards(), request(strategy="ai"))
        self.assertEqual([row["strategy"] for row in grounding["rows"]], ["macd", "rsi", "RSI+EMA+VWAP"])
        self.assertFalse(grounding["none_pass"])
        self.assertNotIn("TEST", json.dumps(grounding))  # anonymized

    def test_model_payload_only_changes_when_scorecards_are_given(self):
        snapshot = {"features": {"bars": 0}, "grid": [], "walk_forward": {"folds": [], "ranking": []}}
        req = request(strategy="ai")
        self.assertNotIn("scorecards", strategy_picker.model_payload(snapshot, req))
        self.assertIn("scorecards", strategy_picker.model_payload(snapshot, req, scorecards()))

    def test_choose_plan_with_mocked_model_respects_the_gate(self):
        snapshot = {"features": {"bars": 100}, "grid": [{"strategy": "rsi", "settings": {}, "score": 1,
                                                          "metrics": {}}],
                    "walk_forward": {"folds": [], "ranking": []}}
        raw = {"candidates": [{"strategy": "rsi", "parameters": [], "rationale": "x"},
                              {"strategy": "macd", "parameters": [], "rationale": "y"}],
               "regime_schedule": {"trend": "rsi", "range": "flat"},
               "risk": {"risk_pct": 0.005, "stop_atr": 1.5, "target_atr": 3}, "rationale": "r"}
        seen = []

        async def ask(payload):
            seen.append(payload)
            return "mock-model", json.dumps(raw)
        plan = asyncio.run(strategy_picker.choose_plan(snapshot, request(strategy="ai"), ask=ask,
                                                       scorecards=scorecards()))
        self.assertIn("scorecards", seen[0])
        self.assertEqual(plan["primary"], "macd")
        self.assertEqual(plan["source"], "model")
        unchanged = asyncio.run(strategy_picker.choose_plan(snapshot, request(strategy="ai"), ask=ask))
        self.assertNotIn("gate", unchanged)
        self.assertNotIn("scorecards", seen[1])
        self.assertEqual(unchanged["primary"], "rsi")


if __name__ == "__main__":
    unittest.main()
