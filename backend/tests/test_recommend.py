"""Wave 7 stage B: stored scorecards, re-scoring on read, gate settings, refresh jobs, HTTP endpoints and the
gate-acknowledgement check at automation start. Temporary databases, fake sweeps, no network, no model calls."""
import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
import logging
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from backend import database, horizons, main, paper_automation as pa, recommend, sweep
from backend.database import migrate_database
from backend.scorecard import DEFAULT_GATE, build_scorecard, merge_gate
from backend.tests.test_wave2_automation import Case

NOW = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
GENERATED = "2026-12-15T21:00:00Z"


def make_card(symbol="SPY", strategy="ema_cross", interval="15m", horizon="intraday", *, win=30.0, loss=-15.0,
              n=120, folds=(100.0, 50.0, -10.0, 80.0), tax_rate=0.35):
    """A scorecard from alternating win/loss trades: profit factor = win / |loss|, expectancy (win + loss) / 2."""
    pnls = [win if i % 2 == 0 else loss for i in range(n)]
    trades = [{"net_pnl": p, "gross_pnl": p + 1.0, "r_multiple": p / 15.0} for p in pnls]
    equities, equity = [10_000.0], 10_000.0
    for p in pnls:
        equity += p
        equities.append(equity)
    card = build_scorecard(symbol=symbol, horizon=horizon, strategy=strategy, params={"ema_cross": {"short": 9}},
                           exit_profile={"horizon": horizon}, interval=interval, interval_minutes=15,
                           oos_trades=trades, oos_equities=equities, starting_equity=10_000.0, total_costs=n * 1.0,
                           fold_net=list(folds), trials=48, period={"start": "2026-01-02T14:30:00Z",
                                                                    "end": "2026-12-01T20:45:00Z"},
                           tax_rate=tax_rate)
    card["spy_benchmark"] = {"symbol": "SPY", "status": "ok", "beats": True}
    card["engine_rules"] = sweep.ENGINE_RULES
    return card


def sweep_result(cards, *, generated_at=GENERATED, deflated=None, with_pnls=False):
    details = {}
    for index, card in enumerate(cards):
        key = sweep.result_key(card["symbol"], card["horizon"], card["interval"], card["strategy"])
        detail = {"key": key, "folds": [{"fold": i + 1, "test_net_pnl": v} for i, v in enumerate([100.0, 50.0, -10.0, 80.0])],
                  "multiple_testing": {"t_stat": (deflated or {}).get(index, 1.0)
                                       + sweep.expected_max_z(sweep.symbol_trial_count()),
                                       "deflated_t": (deflated or {}).get(index, 1.0), "clears_hurdle": True}}
        if with_pnls:
            detail["oos_pnls"] = with_pnls[index]
        details[key] = detail
    horizons_used = sorted({c["horizon"] for c in cards})
    return {"generated_at": generated_at, "config": {"symbols": sorted({c["symbol"] for c in cards}),
                                                     "horizons": horizons_used},
            "config_hash": "abc", "pass_bar": DEFAULT_GATE.to_dict(), "tax_rate": 0.35, "scorecards": cards,
            "details": details, "loads": {},
            "summary": {"total": len(cards), "passed": sum(c["passed"] for c in cards),
                        "none_pass": not any(c["passed"] for c in cards), "passed_after_haircut": 0,
                        "message": "ok", "ranked": [], "trials": {}}}


class DbCase(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory(dir=Path.cwd())
        self.db = Path(self.directory.name) / "recommend.sqlite3"
        migrate_database(self.db)

    def tearDown(self):
        self.directory.cleanup()

    def load(self, horizon="intraday", symbol=None, **kwargs):
        return recommend.load_recommendations(self.db, horizon, symbol, now=kwargs.pop("now", NOW), **kwargs)


class MigrationTests(unittest.TestCase):
    def test_v6_database_upgrades_to_v7_and_keeps_rows(self):
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            path = Path(folder) / "v6.sqlite3"
            with patch.object(database, "SCHEMA_VERSION", 6):
                migrate_database(path)
            with closing(sqlite3.connect(path)) as c, c:
                self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], 6)
                self.assertIsNone(c.execute("SELECT 1 FROM sqlite_master WHERE name='strategy_scorecards'").fetchone())
                c.execute("""INSERT INTO paper_automation_runs (id, book, symbol, interval, strategy, short_window,
                             long_window, started_at, test_mode) VALUES ('r', 'live', 'AAPL', '15m', 's', 2, 3, 't', 0)""")
                c.execute("""INSERT INTO automation_run_settings (run, strategy, horizon, gate_acknowledged)
                             VALUES ('r', 'sma', 'intraday', 1)""")
            migrate_database(path)
            migrate_database(path)      # idempotent
            with closing(sqlite3.connect(path)) as c, c:
                self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], database.SCHEMA_VERSION)
                self.assertEqual(c.execute("SELECT version FROM schema_metadata").fetchone()[0], database.SCHEMA_VERSION)
                names = {r[0] for r in c.execute("SELECT name FROM sqlite_master")}
                for name in ("strategy_sweeps", "strategy_scorecards", "strategy_gate_settings",
                             "strategy_scorecards_lookup"):
                    self.assertIn(name, names)
                columns = [r[2] for r in c.execute("PRAGMA index_info(strategy_scorecards_lookup)")]
                self.assertEqual(columns, ["horizon", "symbol", "passed", "rank"])
                self.assertEqual(c.execute("SELECT strategy, horizon, gate_acknowledged FROM automation_run_settings")
                                 .fetchone(), ("sma", "intraday", 1))
                plan = " ".join(r[3] for r in c.execute(
                    "EXPLAIN QUERY PLAN SELECT * FROM strategy_scorecards WHERE horizon = ? AND symbol = ?",
                    ("intraday", "SPY")))
                self.assertIn("USING", plan)        # indexed lookup, never a full scan


class SaveLoadTests(DbCase):
    def test_round_trip_preserves_contract_shape(self):
        card = make_card()
        self.assertTrue(card["passed"])
        sweep_id = recommend.save_sweep(self.db, sweep_result([card]))
        body = self.load()
        self.assertEqual(set(body) >= {"horizon", "generated_at", "stale", "pass_bar", "tax_rate", "none_pass",
                                       "items", "failing"}, True)
        self.assertEqual((body["horizon"], body["generated_at"], body["stale"], body["none_pass"]),
                         ("intraday", GENERATED, False, False))
        item = body["items"][0]
        for key in ("symbol", "horizon", "strategy", "params", "exit_profile", "interval", "scorecard"):
            self.assertIn(key, item)
        self.assertEqual(item["scorecard"]["metrics"], card["metrics"])
        self.assertEqual(item["scorecard"]["checks"], card["checks"])
        self.assertEqual(item["rank"], 1)
        with closing(sqlite3.connect(self.db)) as c:
            row = c.execute("SELECT sweep_id, fold_net, passed FROM strategy_scorecards").fetchone()
            self.assertEqual((row[0], json.loads(row[1]), row[2]), (sweep_id, [100.0, 50.0, -10.0, 80.0], 1))
            self.assertEqual(c.execute("SELECT count(*) FROM strategy_sweeps").fetchone()[0], 1)

    def test_newer_sweep_replaces_the_same_key_and_keeps_others(self):
        recommend.save_sweep(self.db, sweep_result([make_card("SPY"), make_card("QQQ")]))
        recommend.save_sweep(self.db, sweep_result([make_card("SPY", win=14.0)], generated_at="2026-12-16T10:00:00Z"))
        body = self.load()
        self.assertEqual(sorted(i["symbol"] for i in body["items"] + body["failing"]), ["QQQ", "SPY"])
        self.assertEqual(body["generated_at"], "2026-12-16T10:00:00Z")
        spy = next(i for i in body["items"] + body["failing"] if i["symbol"] == "SPY")
        self.assertFalse(spy["scorecard"]["passed"])      # profit factor 14/15 < 1.3

    def test_real_sweep_output_saves(self):
        result = sweep.run_sweep(["SPY"], ["swing"], bars_for=lambda *a: [], now=NOW)
        recommend.save_sweep(self.db, result)
        body = self.load("swing")
        self.assertTrue(body["none_pass"])
        self.assertEqual(body["items"], [])
        self.assertEqual(len(body["failing"]), recommend.MAX_FAILING)
        self.assertFalse(body["stale"])

    def test_symbol_filter_and_validation(self):
        recommend.save_sweep(self.db, sweep_result([make_card("SPY"), make_card("QQQ")]))
        self.assertEqual([i["symbol"] for i in self.load(symbol="qqq")["items"]], ["QQQ"])
        with self.assertRaises(ValueError):
            self.load(symbol="SP Y")
        with self.assertRaises(ValueError):
            self.load("weekly")


class RescoreTests(DbCase):
    def test_gate_change_moves_items_without_a_new_sweep(self):
        strong, weak = make_card("SPY", win=45.0), make_card("QQQ", win=24.0)   # PF 3.0 and 1.6
        recommend.save_sweep(self.db, sweep_result([strong, weak]))
        self.assertEqual([i["symbol"] for i in self.load()["items"]], ["SPY", "QQQ"])
        recommend.set_gate(self.db, {"pass_bar": {"min_profit_factor": 2.0}})
        body = self.load()
        self.assertEqual([i["symbol"] for i in body["items"]], ["SPY"])
        self.assertEqual([i["symbol"] for i in body["failing"]], ["QQQ"])
        failed = [c for c in body["failing"][0]["scorecard"]["checks"] if not c["ok"]]
        self.assertEqual([(c["name"], c["threshold"]) for c in failed], [("profit_factor", 2.0)])
        self.assertIn("Did not pass the bar: profit_factor.", body["failing"][0]["scorecard"]["notes"])
        self.assertEqual(body["pass_bar"]["min_profit_factor"], 2.0)
        recommend.set_gate(self.db, {"pass_bar": {"min_profit_factor": 3.5}})
        body = self.load()
        self.assertTrue(body["none_pass"])
        self.assertEqual(body["items"], [])
        recommend.set_gate(self.db, {"pass_bar": {"min_profit_factor": 1.3}})
        self.assertEqual(len(self.load()["items"]), 2)
        with closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM strategy_sweeps").fetchone()[0], 1)

    def test_min_trades_and_fold_checks_rescore(self):
        recommend.save_sweep(self.db, sweep_result([make_card(n=120)]))
        recommend.set_gate(self.db, {"min_trades": 200})
        self.assertTrue(self.load()["none_pass"])
        recommend.set_gate(self.db, {"min_trades": 100, "min_positive_fold_fraction": 0.75})   # 3 of 4 is not > 75%
        self.assertTrue(self.load()["none_pass"])

    def test_tax_rate_change_rescored_on_read(self):
        card = make_card()          # 60 x 30 - 60 x 15 = 900 net
        recommend.save_sweep(self.db, sweep_result([card]))
        metrics = self.load()["items"][0]["scorecard"]["metrics"]
        self.assertAlmostEqual(metrics["tax"], 900 * 0.35)
        recommend.set_gate(self.db, {"tax_rate": 0.5})
        body = self.load()
        metrics = body["items"][0]["scorecard"]["metrics"]
        self.assertEqual(body["tax_rate"], 0.5)
        self.assertEqual(body["items"][0]["scorecard"]["tax_rate"], 0.5)
        self.assertAlmostEqual(metrics["net_pnl"], 900.0)
        self.assertAlmostEqual(metrics["tax"], 450.0)
        self.assertAlmostEqual(metrics["net_pnl_after_tax"], 450.0)

    def test_net_loss_gets_no_tax_credit_and_fails(self):
        recommend.save_sweep(self.db, sweep_result([make_card(win=10.0, loss=-15.0)]))
        recommend.set_gate(self.db, {"tax_rate": 0.8})
        card = self.load()["failing"][0]["scorecard"]
        self.assertEqual(card["metrics"]["tax"], 0.0)
        self.assertAlmostEqual(card["metrics"]["net_pnl_after_tax"], -300.0)
        self.assertFalse(next(c for c in card["checks"] if c["name"] == "net_positive_after_tax")["ok"])

    def test_complete_per_trade_pnls_are_used_for_tax(self):
        card = make_card()
        # A complete per-trade list whose sum differs from the metrics is preferred (it is the finer record).
        pnls = [10.0] * card["metrics"]["trades"]
        recommend.save_sweep(self.db, sweep_result([card], with_pnls=[pnls]))
        metrics = self.load()["items"][0]["scorecard"]["metrics"]
        self.assertAlmostEqual(metrics["net_pnl"], 1200.0)
        # An incomplete list falls back to the exact OOS net.
        recommend.save_sweep(self.db, sweep_result([card], with_pnls=[[1.0, 2.0]]))
        self.assertAlmostEqual(self.load()["items"][0]["scorecard"]["metrics"]["net_pnl"], 900.0)

    def test_rescore_does_not_mutate_and_keeps_strict_checks(self):
        card = make_card()
        copy = json.loads(json.dumps(card))
        stricter = recommend.rescore(card, merge_gate({"max_drawdown_pct": 0.5}), 0.35)
        self.assertEqual(card, copy)
        self.assertEqual(len(stricter["checks"]), 5)


class RankingTests(DbCase):
    def test_passing_ranked_by_after_tax_expectancy_then_folds(self):
        cards = [make_card("SPY", win=24.0), make_card("QQQ", win=45.0), make_card("AAPL", win=30.0),
                 make_card("MSFT", win=30.0, folds=(10.0, 10.0, 10.0, 10.0))]
        recommend.save_sweep(self.db, sweep_result(cards))
        items = self.load()["items"]
        self.assertEqual([i["symbol"] for i in items], ["QQQ", "MSFT", "AAPL", "SPY"])
        self.assertEqual([i["rank"] for i in items], [1, 2, 3, 4])

    def test_failing_capped_and_best_first(self):
        cards = [make_card(sym, strategy=strat, win=w) for sym, strat, w in (
            ("SPY", "macd", 14.0), ("SPY", "rsi", 10.0), ("SPY", "adx", 12.0), ("SPY", "vwap", 13.0),
            ("SPY", "orb", 11.0), ("SPY", "sma_cross", 9.0), ("SPY", "ema_cross", 30.0))]
        recommend.save_sweep(self.db, sweep_result(cards))
        body = self.load()
        self.assertEqual([i["strategy"] for i in body["items"]], ["ema_cross"])
        self.assertEqual(len(body["failing"]), 5)
        self.assertEqual(body["failing"][0]["strategy"], "macd")
        self.assertNotIn("sma_cross", [i["strategy"] for i in body["failing"]])


class StaleEmptyTests(DbCase):
    def test_empty_is_a_calm_state(self):
        body = self.load("scalp")
        self.assertEqual((body["items"], body["failing"], body["none_pass"], body["stale"], body["generated_at"]),
                         ([], [], True, True, None))
        self.assertTrue(body["notes"])
        self.assertEqual(body["pass_bar"], DEFAULT_GATE.to_dict())

    def test_stale_after_max_age(self):
        recommend.save_sweep(self.db, sweep_result([make_card()]))
        self.assertFalse(self.load(now=datetime(2026, 12, 22, 20, 0, tzinfo=UTC))["stale"])
        old = self.load(now=datetime(2026, 12, 22, 21, 0, 1, tzinfo=UTC))
        self.assertTrue(old["stale"])
        self.assertTrue(any("older than 7 days" in n for n in old["notes"]))
        self.assertFalse(self.load(now=datetime(2026, 12, 30, tzinfo=UTC), max_age=timedelta(days=30))["stale"])

    def test_missing_tables_read_as_empty(self):
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            path = Path(folder) / "old.sqlite3"
            with patch.object(database, "SCHEMA_VERSION", 6):
                migrate_database(path)
            body = recommend.load_recommendations(path, "swing", now=NOW)
            self.assertEqual((body["items"], body["stale"]), ([], True))
            self.assertEqual(recommend.get_gate(path), (DEFAULT_GATE, 0.35))


class GateSettingsTests(DbCase):
    def test_defaults_and_partial_update(self):
        gate, tax = recommend.get_gate(self.db)
        payload = recommend.gate_settings_payload(gate, tax)
        self.assertEqual(payload["defaults"], {**DEFAULT_GATE.to_dict(), "tax_rate": 0.35})
        self.assertEqual(payload["pass_bar"]["min_trades"], 100)
        saved = recommend.set_gate(self.db, {"pass_bar": {"min_trades": 150}, "tax_rate": 0.3})
        self.assertEqual((saved["pass_bar"]["min_trades"], saved["pass_bar"]["min_profit_factor"], saved["tax_rate"]),
                         (150, 1.3, 0.3))
        saved = recommend.set_gate(self.db, {"max_drawdown_pct": 12})
        self.assertEqual((saved["pass_bar"]["min_trades"], saved["pass_bar"]["max_drawdown_pct"], saved["tax_rate"]),
                         (150, 12.0, 0.3))

    def test_invalid_values_rejected_not_clamped(self):
        for body in ({"pass_bar": {"min_profit_factor": 0.9}}, {"pass_bar": {"min_trades": 5}},
                     {"pass_bar": {"min_trades": 100.5}}, {"tax_rate": 0.9}, {"tax_rate": -0.1}, {"tax_rate": "x"},
                     {"pass_bar": {"bogus": 1}}, {"bogus": 1}, {"pass_bar": []}, [],
                     {"pass_bar": {"min_trades": 120}, "min_trades": 130}, {"max_drawdown_pct": float("nan")},
                     {"pass_bar": {"require_net_after_tax_positive": 1}}):
            with self.subTest(body=body), self.assertRaises(recommend.GateError):
                recommend.set_gate(self.db, body)
        self.assertEqual(recommend.get_gate(self.db), (DEFAULT_GATE, 0.35))


class ParseRefreshTests(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(recommend.parse_refresh(None), {"horizons": ["scalp", "intraday", "swing"],
                                                        "symbols": list(horizons.UNIVERSE), "fetch": False})
        self.assertEqual(recommend.parse_refresh({"horizon": "Swing", "symbol": "spy"}),
                         {"horizons": ["swing"], "symbols": ["SPY"], "fetch": False})

    def test_bounds_and_validation(self):
        self.assertEqual(recommend.parse_refresh({"symbols": ["amd", "BRK.B"], "fetch": True})["symbols"],
                         ["AMD", "BRK.B"])
        for body in ({"horizon": "weekly"}, {"symbols": [f"S{i}" for i in range(recommend.MAX_REFRESH_SYMBOLS + 1)]}, {"symbols": ["bad sym"]},
                     {"symbols": "SPY"}, {"symbols": [5]}, {"fetch": "yes"}, {"extra": 1}, ["SPY"], {"symbol": ""}):
            with self.subTest(body=body), self.assertRaises(ValueError):
                recommend.parse_refresh(body)


class FakeRunner:
    def __init__(self, *, block=False, fail=None, result=None):
        self.calls = []
        self.release = asyncio.Event() if block else None
        self.fail = fail
        self.result = result

    async def __call__(self, symbols, horizon_names, **options):
        self.calls.append({"symbols": symbols, "horizons": horizon_names, **options})
        for symbol in symbols:
            for name in horizon_names:
                options["progress"](f"{symbol}|{name}", [])
        if self.release is not None:
            await self.release.wait()
        if self.fail:
            raise self.fail
        return self.result or sweep_result([make_card(s, horizon=h, interval=horizons.HORIZONS[h].intervals[0])
                                            for s in symbols for h in horizon_names])


class RefreshJobTests(DbCase):
    def run_async(self, coro):
        return asyncio.run(coro)

    def test_single_flight_progress_and_persist(self):
        runner = FakeRunner(block=True)
        registry = recommend.RefreshRegistry(runner)

        async def scenario():
            request = recommend.parse_refresh({"horizon": "intraday", "symbols": ["SPY", "QQQ"]})
            first, reused = registry.start(self.db, request)
            await asyncio.sleep(0)
            second, reused_again = registry.start(self.db, recommend.parse_refresh({"horizon": "swing"}))
            middle = registry.get(first["job_id"])
            runner.release.set()
            await asyncio.gather(*registry.tasks.values())
            return first, reused, second, reused_again, middle, registry.get(first["job_id"])

        first, reused, second, reused_again, middle, done = self.run_async(scenario())
        self.assertEqual((reused, reused_again, second["job_id"]), (False, True, first["job_id"]))
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(middle["status"], "running")
        self.assertEqual(middle["progress"]["total"], 2)
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["progress"]["done"], 2)
        self.assertIsNotNone(done["sweep_id"])
        self.assertIsNotNone(done["finished"])
        call = runner.calls[0]
        self.assertEqual((call["fetch"], call["gate"], call["tax_rate"]), (False, DEFAULT_GATE, 0.35))
        self.assertEqual([i["symbol"] for i in self.load()["items"]], ["QQQ", "SPY"])

    def test_stored_gate_is_used_and_new_job_after_finish(self):
        recommend.set_gate(self.db, {"min_trades": 150, "tax_rate": 0.25})
        runner = FakeRunner()
        registry = recommend.RefreshRegistry(runner)

        async def scenario():
            a, _ = registry.start(self.db, recommend.parse_refresh({"horizon": "swing", "symbol": "SPY"}))
            await asyncio.gather(*registry.tasks.values())
            b, reused = registry.start(self.db, recommend.parse_refresh({"horizon": "swing", "symbol": "SPY"}))
            await asyncio.gather(*registry.tasks.values())
            return a, b, reused

        a, b, reused = self.run_async(scenario())
        self.assertNotEqual(a["job_id"], b["job_id"])
        self.assertFalse(reused)
        self.assertEqual(runner.calls[0]["gate"].min_trades, 150)
        self.assertEqual(runner.calls[0]["tax_rate"], 0.25)

    def test_error_is_captured_without_secrets(self):
        registry = recommend.RefreshRegistry(FakeRunner(fail=RuntimeError("apikey=SUPERSECRET123 boom")))
        bad_value = recommend.RefreshRegistry(FakeRunner(fail=ValueError("history failed token=abc123def")))

        async def scenario(reg):
            job, _ = reg.start(self.db, recommend.parse_refresh({"horizon": "swing", "symbol": "SPY"}))
            await asyncio.gather(*reg.tasks.values(), return_exceptions=True)
            return reg.get(job["job_id"])

        with self.assertLogs("backend.recommend", level=logging.ERROR):
            job = self.run_async(scenario(registry))
        self.assertEqual(job["status"], "error")
        self.assertNotIn("SUPERSECRET", job["error"])
        self.assertIn("RuntimeError", job["error"])
        with self.assertLogs("backend.recommend", level=logging.ERROR):
            job = self.run_async(scenario(bad_value))
        self.assertNotIn("abc123def", job["error"])
        self.assertIn("history failed", job["error"])
        self.assertEqual(self.load("swing")["items"], [])

    def test_shutdown_cancels_running_job(self):
        runner = FakeRunner(block=True)
        registry = recommend.RefreshRegistry(runner)

        async def scenario():
            job, _ = registry.start(self.db, recommend.parse_refresh({"horizon": "swing", "symbol": "SPY"}))
            await asyncio.sleep(0)
            await registry.shutdown()
            return registry.get(job["job_id"])

        job = self.run_async(scenario())
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(registry.tasks, {})
        self.assertIsNone(registry.running())

    def test_job_registry_is_bounded(self):
        registry = recommend.RefreshRegistry(FakeRunner(), max_jobs=3)

        async def scenario():
            ids = []
            for _ in range(5):
                job, _ = registry.start(self.db, recommend.parse_refresh({"horizon": "swing", "symbol": "SPY"}))
                ids.append(job["job_id"])
                await asyncio.gather(*registry.tasks.values())
            return ids

        ids = self.run_async(scenario())
        self.assertEqual(list(registry.jobs), ids[-3:])

    def test_fetch_flag_is_passed_and_logged(self):
        runner = FakeRunner()
        registry = recommend.RefreshRegistry(runner)

        async def scenario():
            registry.start(self.db, recommend.parse_refresh({"horizon": "swing", "symbol": "SPY", "fetch": True}))
            await asyncio.gather(*registry.tasks.values())

        with self.assertLogs("backend.recommend", level=logging.WARNING) as logs:
            self.run_async(scenario())
        self.assertTrue(runner.calls[0]["fetch"])
        self.assertTrue(any("spends API calls" in line for line in logs.output))

    def test_default_refresh_uses_cache_only_and_no_network(self):
        """The real sweep path with fetch false never reaches history.get_history (Schwab/Massive)."""
        from backend import history

        async def forbidden(*args, **kwargs):
            raise AssertionError("network history fetch attempted")

        registry = recommend.RefreshRegistry()      # real sweep.run_sweep_async

        async def scenario():
            job, _ = registry.start(self.db, recommend.parse_refresh({"horizon": "swing", "symbol": "SPY"}))
            await asyncio.gather(*registry.tasks.values())
            return registry.get(job["job_id"])

        with patch.object(history, "get_history", forbidden):
            job = self.run_async(scenario())
        self.assertEqual(job["status"], "done", job["error"])
        self.assertFalse(job["fetch"])
        body = self.load("swing")
        self.assertTrue(body["none_pass"])
        self.assertTrue(body["failing"])


async def call(method, path, body=None, query="", headers=()):
    payload = json.dumps(body).encode() if body is not None else b""
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "path": path,
             "raw_path": path.encode(), "query_string": query.encode(), "root_path": "", "scheme": "http",
             "server": ("127.0.0.1", 8000), "client": ("127.0.0.1", 5000),
             "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode()),
                         *headers]}
    messages, sent = [{"type": "http.request", "body": payload, "more_body": False}], []

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    await main.app(scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    data = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, json.loads(data) if data else None


class HttpTests(DbCase):
    def setUp(self):
        super().setUp()
        self.feed = patch.object(main.app.state, "feed", type("Feed", (), {"db_path": self.db})(), create=True)
        self.feed.start()
        self.runner = FakeRunner()
        self.registry = patch.object(recommend, "REFRESH", recommend.RefreshRegistry(self.runner))
        self.registry.start()

    def tearDown(self):
        self.registry.stop()
        self.feed.stop()
        super().tearDown()

    def http(self, *args, **kwargs):
        return asyncio.run(call(*args, **kwargs))

    def test_horizons_catalog(self):
        status, body = self.http("GET", "/api/horizons")
        self.assertEqual(status, 200)
        self.assertEqual([h["name"] for h in body["horizons"]], ["scalp", "intraday", "swing"])
        self.assertEqual(body["universe"], list(horizons.UNIVERSE))

    def test_recommendations_empty_and_validation(self):
        status, body = self.http("GET", "/api/recommendations", query="horizon=swing")
        self.assertEqual(status, 200)
        self.assertEqual((body["items"], body["failing"], body["none_pass"], body["stale"]), ([], [], True, True))
        self.assertTrue(body["notes"])
        self.assertEqual(self.http("GET", "/api/recommendations", query="horizon=weekly")[0], 422)
        self.assertEqual(self.http("GET", "/api/recommendations", query="horizon=swing&symbol=bad%20sym")[0], 422)
        self.assertEqual(self.http("GET", "/api/recommendations", query="horizon=swing&symbol=" + "A" * 17)[0], 422)

    def test_recommendations_rescored_through_http(self):
        recommend.save_sweep(self.db, sweep_result([make_card("SPY", win=45.0), make_card("QQQ", win=24.0)]))
        status, body = self.http("GET", "/api/recommendations", query="horizon=intraday")
        self.assertEqual((status, [i["symbol"] for i in body["items"]]), (200, ["SPY", "QQQ"]))
        status, saved = self.http("PUT", "/api/strategy-gate",
                                  {"pass_bar": {"min_profit_factor": 2.0, "max_drawdown_pct": 10,
                                                "min_trades": 100, "min_positive_fold_fraction": 0.5},
                                   "tax_rate": 0.35})
        self.assertEqual(status, 200)
        self.assertEqual(saved["pass_bar"]["min_profit_factor"], 2.0)
        body = self.http("GET", "/api/recommendations", query="horizon=intraday&symbol=qqq")[1]
        self.assertEqual((body["items"], [i["symbol"] for i in body["failing"]]), ([], ["QQQ"]))

    def test_strategy_gate_get_put_and_422(self):
        status, body = self.http("GET", "/api/strategy-gate")
        self.assertEqual(status, 200)
        self.assertEqual((body["pass_bar"]["min_profit_factor"], body["tax_rate"], body["defaults"]["tax_rate"]),
                         (1.3, 0.35, 0.35))
        for bad in ({"pass_bar": {"min_profit_factor": 0.5}}, {"tax_rate": 0.95}, {"nope": True}):
            with self.subTest(bad=bad):
                status, error = self.http("PUT", "/api/strategy-gate", bad)
                self.assertEqual(status, 422)
        self.assertEqual(self.http("PUT", "/api/strategy-gate", [1, 2])[0], 422)
        foreign = self.http("PUT", "/api/strategy-gate", {"tax_rate": 0.3}, headers=[(b"origin", b"https://evil.example")])
        self.assertEqual(foreign[0], 403)
        self.assertEqual(self.http("GET", "/api/strategy-gate")[1]["tax_rate"], 0.35)

    def test_refresh_endpoint_and_job_lifecycle(self):
        async def scenario():
            first = await call("POST", "/api/recommendations/refresh", {"horizon": "swing", "symbol": "SPY"})
            job_id = first[1]["job_id"]
            await asyncio.gather(*recommend.REFRESH.tasks.values())
            job = await call("GET", f"/api/recommendations/jobs/{job_id}")
            missing = await call("GET", "/api/recommendations/jobs/unknown")
            bad = await call("POST", "/api/recommendations/refresh", {"symbols": [f"S{i}" for i in range(recommend.MAX_REFRESH_SYMBOLS + 1)]})
            unknown = await call("POST", "/api/recommendations/refresh", {"horizon": "weekly"})
            empty = await call("POST", "/api/recommendations/refresh")
            await asyncio.gather(*recommend.REFRESH.tasks.values())
            return first, job, missing, bad, unknown, empty

        first, job, missing, bad, unknown, empty = asyncio.run(scenario())
        self.assertEqual(first[0], 202)
        self.assertEqual((first[1]["status"], first[1]["reused"], first[1]["fetch"]), ("running", False, False))
        self.assertEqual((job[0], job[1]["status"]), (200, "done"))
        self.assertEqual(missing[0], 404)
        self.assertEqual((bad[0], unknown[0]), (422, 422))
        self.assertEqual(empty[0], 202)
        self.assertEqual(self.runner.calls[1]["horizons"], ["scalp", "intraday", "swing"])
        self.assertEqual(self.runner.calls[1]["symbols"], list(horizons.UNIVERSE))
        items = self.http("GET", "/api/recommendations", query="horizon=swing")[1]["items"]
        self.assertEqual(sorted(i["symbol"] for i in items), sorted(horizons.UNIVERSE))

    def test_refresh_reuses_running_job(self):
        self.runner.release = asyncio.Event()

        async def scenario():
            self.runner.release = asyncio.Event()
            a = await call("POST", "/api/recommendations/refresh", {"horizon": "swing"})
            b = await call("POST", "/api/recommendations/refresh", {"horizon": "scalp"})
            self.runner.release.set()
            await asyncio.gather(*recommend.REFRESH.tasks.values())
            return a, b

        a, b = asyncio.run(scenario())
        self.assertEqual((a[0], b[0]), (202, 202))
        self.assertEqual(b[1]["job_id"], a[1]["job_id"])
        self.assertTrue(b[1]["reused"])
        self.assertEqual(len(self.runner.calls), 1)


class GateAcknowledgementTests(Case):
    """Matrix: passing evidence, failing without ack (409), failing with ack, no evidence."""

    def setUp(self):
        super().setUp()
        self.feed = patch.object(main.app.state, "feed", type("Feed", (), {"db_path": self.db})(), create=True)
        self.feed.start()

    def tearDown(self):
        self.feed.stop()
        super().tearDown()

    def store(self, *cards):
        recommend.save_sweep(self.db, sweep_result(list(cards)))

    def run_start(self, **settings):
        body = {"symbol": "AAPL", "book": "live", "mode": "ema", "horizon": "intraday", "interval": "15m",
                "legacy_mode": True, **settings}
        return asyncio.run(call("POST", "/api/paper/automation/start", body))

    def acknowledged(self, run_id):
        return self.rows("SELECT gate_acknowledged FROM automation_run_settings WHERE run=?", run_id)[0][
            "gate_acknowledged"]

    def test_no_evidence_starts_and_keeps_ack_as_sent(self):
        status, body = self.run_start()
        self.assertEqual(status, 201, body)
        self.assertIsNone(self.acknowledged(body["run"]["id"]))
        status, body = self.run_start(gate_acknowledged=False)
        self.assertEqual(status, 201, body)
        self.assertEqual(self.acknowledged(body["run"]["id"]), 0)

    def test_passing_scorecard_needs_no_ack(self):
        self.store(make_card("AAPL", "ema_cross", "15m"))
        status, body = self.run_start()
        self.assertEqual(status, 201, body)

    def test_failing_scorecard_without_ack_is_409(self):
        self.store(make_card("AAPL", "ema_cross", "15m", win=14.0))
        status, body = self.run_start()
        self.assertEqual(status, 409)
        self.assertIn("did not pass the strategy gate", body["detail"])
        self.assertIn("Profit factor", body["detail"])
        self.assertEqual(self.rows("SELECT count(*) AS n FROM paper_automation_runs")[0]["n"], 0)
        status, body = self.run_start(gate_acknowledged=False)
        self.assertEqual(status, 409)

    def test_failing_scorecard_with_ack_starts(self):
        self.store(make_card("AAPL", "ema_cross", "15m", win=14.0))
        status, body = self.run_start(gate_acknowledged=True)
        self.assertEqual(status, 201, body)
        self.assertEqual(self.acknowledged(body["run"]["id"]), 1)

    def test_current_gate_decides_not_the_stored_verdict(self):
        self.store(make_card("AAPL", "ema_cross", "15m", win=24.0))          # PF 1.6 passes the default bar
        self.assertEqual(self.run_start()[0], 201)
        recommend.set_gate(self.db, {"min_profit_factor": 2.0})
        self.assertEqual(self.run_start()[0], 409)

    def test_matching_rules(self):
        self.store(make_card("AAPL", "ema_cross", "1h", win=14.0), make_card("AAPL", "sma_cross", "15m", win=14.0))
        # A failing card for another interval counts when the run's interval has none.
        self.assertEqual(self.run_start()[0], 409)
        # Another strategy, symbol or no horizon: no evidence for this run.
        self.assertEqual(self.run_start(mode="rsi")[0], 201)
        self.assertEqual(self.run_start(symbol="MSFT")[0], 201)
        status, body = self.run_start(horizon=None, interval="1m")
        self.assertEqual(status, 201, body)
        # "sma" mode maps to the sma_cross family.
        self.assertEqual(self.run_start(mode="sma")[0], 409)
        # A passing card for the exact interval wins over a failing one elsewhere.
        self.store(make_card("AAPL", "ema_cross", "15m"))
        self.assertEqual(self.run_start()[0], 201)

    def test_without_horizon_existing_start_unchanged(self):
        self.store(make_card("AAPL", "sma_cross", "1m", horizon="scalp", win=14.0))
        state = self.start(mode="sma")
        self.assertTrue(state["run"]["id"])


if __name__ == "__main__":
    unittest.main()
