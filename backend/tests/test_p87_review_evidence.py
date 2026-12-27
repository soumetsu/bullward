"""Prompt 87 A, Codex review fixes: SPY window, one verdict everywhere, the persisted search count, evidence scope and
invalid or corrected quotes (AS-2, AS-3, AS-4, AS-5, AS-13). Round 3 adds AS2-1 and the ATR warm-up."""
import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from backend import backtest, history, recommend, risk, sweep
from backend.database import migrate_database
from backend.tests.test_backtest_engine import bar, request, run_with_votes
from backend.tests.test_p87_sweep_evidence import equity_path, spy_from
from backend.tests.test_recommend import make_card, sweep_result
from backend.tests.test_sweep import PLANTED, SMALL

NOW = datetime(2026, 12, 16, 12, tzinfo=UTC)
STEADY = [0.002, -0.001] * 10


class SpyWindowTests(unittest.TestCase):
    """AS-2: SPY covers exactly the strategy's out-of-sample window, from its first open to its last close."""

    def setUp(self):
        self.path = equity_path(STEADY)
        self.spy = spy_from(self.path, [2 * r for r in STEADY])

    def block(self, spy, path=None):
        return sweep.spy_benchmark(path or self.path, 10_000.0, spy)

    def test_a_bar_before_the_window_changes_nothing(self):
        earlier = {**self.spy[0], "timestamp": "2026-01-02T14:30:00Z", "open": 470.0, "high": 481.0, "low": 469.0,
                   "close": 480.0}
        alone, padded = self.block(self.spy), self.block([earlier, *self.spy])
        self.assertFalse(alone["beats"])
        self.assertEqual(padded, alone)

    def test_a_missing_first_or_last_session_is_unavailable(self):
        path = equity_path([*STEADY, -0.05])                    # the final session loses 5%
        spy = spy_from(path, [2 * r for r in STEADY] + [0.0])
        for label, bars in (("last", spy[:-1]), ("first", spy[1:])):
            with self.subTest(missing=label):
                block = self.block(bars, path)
                self.assertEqual((block["status"], block["beats"]), ("unavailable", None))
                self.assertIn(label, block["reason"])

    def test_an_interior_gap_is_one_longer_sample_for_both_sides(self):
        path = equity_path(STEADY * 2)
        spy = spy_from(path, [2 * r for r in STEADY * 2])
        full, gapped = self.block(spy, path), self.block(spy[:7] + spy[8:], path)
        self.assertEqual((gapped["status"], gapped["sessions"], gapped["missing_sessions"]), ("ok", 39, 1))
        self.assertAlmostEqual(gapped["strategy_net_pnl"], full["strategy_net_pnl"], places=6)
        self.assertAlmostEqual(gapped["unscaled_net_pnl"], full["unscaled_net_pnl"], places=4)
        self.assertAlmostEqual(gapped["scale"], 0.5, places=2)

    def test_a_verdict_without_an_ok_status_is_never_a_pass(self):
        card = dict(make_card("AAA"), spy_benchmark={"status": "unavailable", "beats": True})
        verdict = recommend.evidence_of(card, {"multiple_testing": {"t_stat": 5.0}})
        self.assertFalse(verdict["auto_eligible"])
        self.assertIn("SPY", verdict["evidence_reasons"][0])


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.db = Path(self.folder.name) / "e.sqlite3"
        migrate_database(self.db)

    def save(self, *cards, t=9.0, searched=None, trials=None):
        result = sweep_result(list(cards))
        for detail in result["details"].values():
            detail["multiple_testing"] = {"t_stat": t, "trials": trials or 224}
            if searched:
                detail["searched"] = searched
        recommend.save_sweep(self.db, result)

    def item(self, horizon="intraday", symbol="AAA"):
        body = recommend.load_recommendations(self.db, horizon, symbol, now=NOW)
        return (body["items"] + body["failing"])[0]


class OneVerdictTests(StoreCase):
    """AS-3: the start guard, the listing and the coverage use the amended bar; the owner can still acknowledge."""

    def guard(self, acknowledged=None):
        return recommend.require_acknowledgement(self.db, "AAA", "intraday", "ema", "15m", acknowledged)

    def test_legacy_and_spy_losing_cards_need_an_acknowledgement(self):
        legacy = make_card("AAA")
        legacy.pop("spy_benchmark")
        loses = dict(make_card("AAA"), spy_benchmark={"status": "ok", "beats": False})
        for built, word in ((legacy, "refresh"), (loses, "SPY")):
            with self.subTest(word=word):
                self.save(built)
                evidence = recommend.gate_evidence(self.db, "AAA", "intraday", "ema", "15m")
                self.assertEqual(evidence["status"], "weak")
                with self.assertRaises(ValueError) as error:
                    self.guard()
                self.assertIn(word, str(error.exception))
                self.assertIn("gate_acknowledged", str(error.exception))
                self.assertIsNone(self.guard(True))                             # D8: the owner can still start it
                shown = self.item()
                self.assertTrue(shown["scorecard"]["passed"])                   # the base bar stays visible
                self.assertFalse(shown["scorecard"]["auto_eligible"])           # and the card carries the verdict
                self.assertEqual(shown["scorecard"]["evidence"], recommend.WEAK)
                self.assertEqual(shown["scorecard"]["evidence_reasons"], shown["evidence_reasons"])
                coverage = recommend.scorecard_coverage(self.db, ["AAA"])["AAA"]
                self.assertEqual((coverage["passing"], coverage["eligible"]), (1, 0))

    def test_an_eligible_card_starts_without_one(self):
        self.save(make_card("AAA"))
        self.assertEqual(recommend.gate_evidence(self.db, "AAA", "intraday", "ema", "15m")["status"], "passed")
        self.assertIsNone(self.guard())
        self.assertEqual(recommend.scorecard_coverage(self.db, ["AAA"])["AAA"]["eligible"], 1)

    def test_sweep_summary_counts_the_same_verdict(self):
        flat = [{**b, "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0} for b in PLANTED]
        bars = lambda s, h, i: PLANTED if s == "TST" else flat           # noqa: E731  (no SPY variation to match)
        result = sweep.run_sweep(["TST"], ["swing"], bars_for=bars, now=NOW, **SMALL)
        self.assertTrue(any(card["passed"] for card in result["scorecards"]))       # the base bar alone would count
        self.assertEqual(result["summary"]["passed_after_haircut"], 0)
        self.assertTrue(all(row["auto_eligible"] is False for row in result["summary"]["ranked"]))


class EngineRevisionTests(StoreCase):
    """AS3-1: a card counts for automatic selection only when it was tested under the current simulation rules."""

    def test_every_sweep_card_records_the_rules_it_was_tested_under(self):
        result = sweep.run_sweep(["TST"], ["swing"], bars_for=lambda s, h, i: PLANTED, now=NOW, **SMALL)
        self.assertEqual({card["engine_rules"] for card in result["scorecards"]}, {sweep.ENGINE_RULES})
        recommend.save_sweep(self.db, result)
        self.assertEqual(self.item("swing", "TST")["scorecard"]["engine_rules"], sweep.ENGINE_RULES)

    def test_an_older_or_unrecorded_revision_needs_a_refresh(self):
        now = sweep.ENGINE_RULES
        self.save(make_card("AAA"), t=8.0)
        self.assertEqual((self.item()["auto_eligible"], self.item()["evidence_reasons"]), (True, []))
        self.assertEqual(recommend.gate_evidence(self.db, "AAA", "intraday", "ema", "15m")["status"], "passed")
        for tested, words in ((now - 1, f"version {now - 1}, now {now}"), (None, f"not recorded, now {now}"),
                              ("3", "not recorded"), (True, "not recorded")):
            with self.subTest(tested=tested):
                card = make_card("AAA")
                card["engine_rules"] = tested
                if tested is None:
                    card.pop("engine_rules")
                self.save(card, t=8.0)
                shown = self.item()
                self.assertTrue(shown["scorecard"]["passed"])                    # the base bar stays visible
                self.assertEqual((shown["auto_eligible"], shown["evidence"]), (False, recommend.WEAK))
                [reason] = shown["evidence_reasons"]
                self.assertIn("Run a refresh", reason)
                self.assertIn(words, reason)
                self.assertIn("refresh", " ".join(recommend.load_recommendations(self.db, "intraday", now=NOW)["notes"]))
                guard = lambda ack: recommend.require_acknowledgement(self.db, "AAA", "intraday", "ema", "15m", ack)  # noqa: E731
                with self.assertRaisesRegex(ValueError, "Run a refresh.*gate_acknowledged"):
                    guard(None)
                self.assertIsNone(guard(True))                                   # the owner can still start it
        self.save(make_card("AAA"), t=8.0)                                       # the refresh clears it
        self.assertTrue(self.item()["auto_eligible"])

    def test_a_newer_revision_needs_a_refresh_too(self):
        """AS4-3: after a rollback, a card from newer rules is not evidence for the rules this app runs."""
        card = make_card("AAA")
        card["engine_rules"] = sweep.ENGINE_RULES + 1
        self.save(card, t=8.0)
        shown = self.item()
        self.assertEqual((shown["auto_eligible"], shown["evidence"]), (False, recommend.WEAK))
        self.assertIn(f"newer simulation rules (version {sweep.ENGINE_RULES + 1})", shown["evidence_reasons"][0])

    def test_a_fixed_multi_symbol_start_checks_every_symbol(self):
        """AS4-1: a fixed run trades its strategy on every symbol, so a weak secondary card needs the acknowledgement."""
        from backend import paper_automation as pa
        old = make_card("BBB")
        old["engine_rules"] = sweep.ENGINE_RULES - 1
        self.save(make_card("AAA"), old, t=8.0)
        start = pa.AutomationStart(legacy_mode=True, book="live", symbol="AAA", symbols=["AAA", "BBB"], mode="ema", horizon="intraday",
                                   interval="15m")
        with self.assertRaisesRegex(ValueError, "BBB.*gate_acknowledged"):
            pa.start_automation(self.db, start)
        with mock.patch.object(recommend, "require_acknowledgement") as guard:
            pa.start_automation(self.db, start.model_copy(update={"gate_acknowledged": True}))
        self.assertEqual([call.args[1] for call in guard.call_args_list], ["AAA", "BBB"])

    def test_editing_a_fixed_run_checks_the_evidence_it_adds(self):
        """AS5-1: adding a symbol, or moving the horizon or interval, of a running fixed-strategy run meets the start's
        evidence check; edits that keep them do not."""
        from backend import paper_automation as pa, standing_routes
        weak = make_card("BBB")
        weak["engine_rules"] = sweep.ENGINE_RULES - 1
        weak_scalp = make_card("AAA", horizon="scalp", interval="1m")
        weak_scalp["engine_rules"] = sweep.ENGINE_RULES - 1
        self.save(make_card("AAA"), weak, make_card("CCC"), weak_scalp, t=8.0)
        run = pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, book="live", symbol="AAA", mode="ema", horizon="intraday",
                                                              interval="15m"))["run"]["id"]
        edit = standing_routes.SettingsEdit
        with self.assertRaisesRegex(ValueError, "BBB.*Start a new run to acknowledge it"):
            standing_routes.update_settings(self.db, run, edit(symbols=["AAA", "BBB"]))
        with self.assertRaisesRegex(ValueError, "AAA.*scalp.*Start a new run"):
            standing_routes.update_settings(self.db, run, edit(horizon="scalp", interval="1m"))
        saved = standing_routes.update_settings(self.db, run, edit(symbols=["AAA", "CCC"]))["settings"]
        self.assertEqual(saved["symbols"], ["AAA", "CCC"])
        self.assertEqual(standing_routes.update_settings(self.db, run, edit(risk_level="conservative"))["settings"]
                         ["risk_level"], "conservative")

    def test_an_older_saved_version_without_a_strategy_is_still_checked(self):
        """AC8-1: a saved version that kept only the run's mode is checked against that mode's evidence, and a fixed
        run whose strategy cannot be read refuses the edit instead of skipping the check."""
        from contextlib import closing
        import json
        import sqlite3
        from backend import paper_automation as pa, standing_routes
        weak = make_card("BBB")
        weak["engine_rules"] = sweep.ENGINE_RULES - 1
        self.save(make_card("AAA"), weak, t=8.0)
        run = pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, book="live", symbol="AAA", mode="ema", horizon="intraday",
                                                              interval="15m"))["run"]["id"]
        edit = standing_routes.SettingsEdit
        standing_routes.update_settings(self.db, run, edit(risk_level="conservative"))
        with closing(sqlite3.connect(self.db)) as c, c:
            version, data = c.execute("SELECT version, settings FROM standing_versions WHERE run=? ORDER BY version "
                                      "DESC LIMIT 1", (run,)).fetchone()
            data = json.loads(data)
            data.pop("strategy", None)
            self.assertEqual(data["mode"], "ema")
            c.execute("UPDATE standing_versions SET settings=? WHERE run=? AND version=?", (json.dumps(data), run, version))
        with self.assertRaisesRegex(ValueError, "BBB.*Start a new run to acknowledge it"):
            standing_routes.update_settings(self.db, run, edit(symbols=["AAA", "BBB"]))
        unreadable = {"symbols": ["AAA", "CCC"], "horizon": "intraday", "interval": "15m"}
        with self.assertRaisesRegex(ValueError, "strategy could not be read"):
            standing_routes._require_fixed_evidence(self.db, unreadable, {"symbols": ["AAA", "CCC", "BBB"]})
        with self.assertRaisesRegex(ValueError, "strategy could not be read"):
            standing_routes._require_fixed_evidence(self.db, unreadable, {"horizon": "scalp", "interval": "1m"})
        # AC9-1: removing a symbol, or saving the same symbols with another setting, has nothing to check.
        self.assertTrue(standing_routes._require_fixed_evidence(self.db, unreadable, {"symbols": ["AAA"]}))
        self.assertTrue(standing_routes._require_fixed_evidence(self.db, unreadable, {"symbols": ["CCC", "AAA"],
                                                                                      "interval": "15m"}))

    def test_an_edit_checked_against_replaced_settings_is_refused(self):
        """AC8-2: two saves without an expected version cannot combine into settings nobody checked. Here a horizon move
        lands between another save's evidence check and its write lock."""
        from backend import paper_automation as pa, standing_routes
        weak_scalp = make_card("BBB", horizon="scalp", interval="1m")
        weak_scalp["engine_rules"] = sweep.ENGINE_RULES - 1
        self.save(make_card("AAA"), make_card("BBB"), make_card("AAA", horizon="scalp", interval="1m"), weak_scalp,
                  t=8.0)
        run = pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, book="live", symbol="AAA", mode="ema", horizon="intraday",
                                                              interval="15m"))["run"]["id"]
        edit = standing_routes.SettingsEdit
        real = standing_routes._require_fixed_evidence
        raced = []

        def check_then_race(db, saved, changes):
            checked = real(db, saved, changes)
            if not raced:
                raced.append(None)                                               # the racing save checks normally
                raced[0] = standing_routes.update_settings(self.db, run, edit(horizon="scalp", interval="1m"))
            return checked
        with mock.patch.object(standing_routes, "_require_fixed_evidence", side_effect=check_then_race):
            with self.assertRaisesRegex(ValueError, "Automation settings changed"):
                standing_routes.update_settings(self.db, run, edit(symbols=["AAA", "BBB"]))
        self.assertEqual(raced[0]["settings"]["symbols"], ["AAA"])
        with self.assertRaisesRegex(ValueError, "BBB.*scalp.*Start a new run"):
            standing_routes.update_settings(self.db, run, edit(symbols=["AAA", "BBB"]))

    def test_the_analyzer_calls_a_base_bar_only_card_weak_not_passed(self):
        """AS4-2: the Analyzer uses the full verdict; a card needing a refresh is not evidence for a Do."""
        from backend import analyzer
        old = make_card("AAA")
        old["engine_rules"] = sweep.ENGINE_RULES - 1
        self.save(old, t=8.0)
        evidence = analyzer._default_evidence(self.db, "AAA", "intraday")
        self.assertEqual(evidence["status"], "weak")
        facts = analyzer._backtest_facts(evidence)
        self.assertEqual(facts["status"], "weak")
        self.assertIn("passes the base bar only", facts["note"])
        self.assertIn("Run a refresh", facts["note"])
        target = {"symbol": "AAA", "kind": "stock"}
        verdict = analyzer.deterministic_verdict(target, {"passed": True, "failures": []}, {"backtest": facts}, [],
                                                 "ok", horizon="intraday")
        self.assertEqual(verdict[0], "wait")
        self.save(make_card("AAA"), t=8.0)                                       # refreshed under the current rules
        self.assertEqual(analyzer._default_evidence(self.db, "AAA", "intraday")["status"], "passed")


class SearchCountTests(StoreCase):
    """AS-4: expected-maximum deflation is named as such, and every configuration ever searched keeps counting."""

    def test_the_default_grid_is_544_and_an_expanded_search_raises_every_card_of_the_symbol(self):
        self.assertEqual(sweep.symbol_trial_count(), 544)
        self.save(make_card("AAA", horizon="scalp", interval="1m"), make_card("AAA"), make_card("BBB"))
        self.assertEqual(self.item()["symbol_trials"], 544)
        self.save(make_card("AAA"), searched=500)                 # one family searched with 500 configurations
        raised = 544 - 16 + 500
        self.assertEqual((self.item()["symbol_trials"], self.item("scalp")["symbol_trials"]), (raised, raised))
        self.save(make_card("AAA"), searched=4)                   # a later partial refresh forgets nothing
        self.assertEqual((self.item()["symbol_trials"], self.item("scalp")["symbol_trials"]), (raised, raised))
        self.assertEqual(self.item(symbol="BBB")["symbol_trials"], 544)

    def test_a_larger_horizon_total_from_an_older_card_is_kept_after_it_is_replaced(self):
        self.save(make_card("AAA"), trials=1_000)
        self.assertEqual(self.item()["symbol_trials"], 544 - 224 + 1_000)
        self.save(make_card("AAA"), trials=24, searched=4)
        self.assertEqual(self.item()["symbol_trials"], 544 - 224 + 1_000)

    def test_a_raised_count_changes_the_evidence_revision_of_every_horizon(self):
        from backend import strategy_selection as sel
        self.save(make_card("AAA", horizon="scalp", interval="1m"), make_card("AAA"))
        before = sel._evidence_revision(self.db, "AAA", "scalp")
        self.save(make_card("AAA"))
        self.assertEqual(sel._evidence_revision(self.db, "AAA", "scalp"), before)
        self.save(make_card("AAA"), searched=500)
        self.assertNotEqual(sel._evidence_revision(self.db, "AAA", "scalp"), before)

    def partial_refresh(self, t=3.5):
        """A four-candidate result for AAA that clears the default 3.0778 hurdle, as run_sweep returns it."""
        result = sweep_result([make_card("AAA")])
        for detail in result["details"].values():
            detail.update(searched=4, multiple_testing={"t_stat": t, "trials": 4})
        result["summary"].update(sweep.summarize(result["scorecards"], result["details"], 0.35))
        return result

    def assert_refused_everywhere(self, summary):
        stored = self.item()
        self.assertEqual((stored["symbol_trials"], stored["search_hurdle_t"]), (4_528, 3.6624))
        self.assertEqual((stored["auto_eligible"], stored["evidence"]), (False, recommend.WEAK))
        self.assertEqual((summary["passed"], summary["passed_after_haircut"]), (1, 0))
        self.assertIn("0 of them also", summary["message"])
        for row in summary.get("ranked", []):
            self.assertEqual({name: row[name] for name in ("auto_eligible", "evidence", "clears_search_hurdle",
                                                           "symbol_trials", "search_hurdle_t")},
                             {name: stored[name] for name in ("auto_eligible", "evidence", "clears_search_hurdle",
                                                              "symbol_trials", "search_hurdle_t")})

    def test_an_expanded_then_partial_refresh_gives_one_verdict(self):
        """AS2-1: the sweep rank, the stored summary, the refresh response and the card use the stored search count."""
        import json
        import sqlite3
        alone = self.partial_refresh()
        self.assertTrue(alone["summary"]["ranked"][0]["auto_eligible"])          # on its own search it would pass
        self.save(make_card("AAA"), searched=4_000)
        recommend.save_sweep(self.db, alone, sweep_id="direct")
        self.assertEqual(len(alone["summary"]["ranked"]), 1)
        self.assert_refused_everywhere(alone["summary"])
        connection = sqlite3.connect(self.db)
        self.addCleanup(connection.close)
        self.assert_refused_everywhere(json.loads(connection.execute(
            "SELECT summary FROM strategy_sweeps WHERE id = 'direct'").fetchone()[0]))

        async def runner(symbols, horizons, *, progress=None, **options):
            result = self.partial_refresh()
            [detail] = result["details"].values()
            progress("AAA|intraday", [{"scorecard": result["scorecards"][0], "detail": detail}])
            return result

        async def refresh():
            registry = recommend.RefreshRegistry(runner)
            job, _ = registry.start(self.db, {"symbols": ["AAA"], "horizons": ["intraday"], "fetch": False})
            await registry.tasks[job["job_id"]]
            return registry.get(job["job_id"])

        job = asyncio.run(refresh())
        self.assertEqual(job["status"], "done", job["error"])
        self.assert_refused_everywhere(job["summary"])

    def test_a_sweep_that_is_not_saved_reads_the_stored_search_too(self):
        """AS2-1: scripts/run_sweep.py prints a verdict without saving; it must not contradict the stored card."""
        self.save(make_card("TST", horizon="swing", interval="1d", strategy="rsi"), searched=4_000)
        counts = {}
        missing = Path(self.folder.name) / "missing.sqlite3"
        # The command line passes no path unless --db is given; bars and search counts then use the app's default.
        for name, db, default in (("fresh", None, missing), ("stored", self.db, missing), ("default", None, self.db)):
            async def load(symbol, horizon, interval, **options):
                return {"bars": PLANTED, "status": "ok", "message": "", "source": "schwab", "start": None, "end": None,
                        "depth_limited": False}
            with mock.patch.object(sweep.horizon_mod, "load_bars", load), \
                    mock.patch.object(history, "default_db_path", return_value=default):
                result = asyncio.run(sweep.run_sweep_async(["TST"], ["swing"], db_path=db, now=NOW, **SMALL))
            self.assertTrue(result["summary"]["ranked"])
            [counts[name]] = {row["symbol_trials"] for row in result["summary"]["ranked"]}
        stored = self.item("swing", "TST")["symbol_trials"]
        self.assertEqual(counts, {"fresh": 544, "stored": stored, "default": stored})
        self.assertFalse(missing.exists())                        # reading never creates a database
        self.assertGreater(counts["stored"], 4_000)

    def test_the_results_table_shows_the_full_verdict_next_to_the_base_bar(self):
        """AS2-1: 'pass' alone read as the full verdict, and 'defl t' as the symbol-wide hurdle."""
        result = self.partial_refresh()
        header, _, row, *rest = sweep.results_table(result).splitlines()
        self.assertEqual([header.split()[i] for i in (4, 5)], ["base", "full"])
        self.assertEqual([row.split()[i] for i in (4, 5)], ["YES", "YES"])
        self.assertNotIn(" pass ", header)
        self.assertIn("hz defl t", header)
        self.assertIn("this horizon's own candidates", " ".join(rest))
        self.save(make_card("AAA"), searched=4_000)
        recommend.save_sweep(self.db, result)
        row = sweep.results_table(result).splitlines()[2]
        self.assertEqual([row.split()[i] for i in (4, 5)], ["YES", "no"])

    def test_the_rule_is_named_as_an_expected_maximum_not_as_significance(self):
        block = sweep.multiple_testing([1.0, -0.5] * 40, 544)
        self.assertEqual(block["method"], "expected_maximum")
        self.assertNotIn("significant", block)
        self.save(make_card("AAA"), t=1.0)
        shown = self.item()
        self.assertFalse(shown["clears_search_hurdle"])
        self.assertAlmostEqual(shown["search_hurdle_t"], 3.0778, places=3)
        notes = recommend.load_recommendations(self.db, "intraday", now=NOW)["notes"]
        text = " ".join([shown["evidence"], *shown["evidence_reasons"], *notes])
        self.assertNotIn("significan", text.lower())
        self.assertIn("544", text)


class EvidenceScopeTests(unittest.TestCase):
    """AS-5: a pooled result validates the rolling rule on the stock; the card says how the published variant did."""

    def test_the_card_separates_the_rolling_rule_from_the_published_variant(self):
        result = sweep.run_sweep(["TST"], ["swing"], bars_for=lambda s, h, i: PLANTED, now=NOW, **SMALL)
        for card in result["scorecards"]:
            scope = card["evidence_scope"]
            self.assertEqual((scope["scope"], scope["instrument"], scope["interval"]), ("rolling_rule", "stock", "1d"))
            key = sweep.result_key(card["symbol"], card["horizon"], card["interval"], card["strategy"])
            folds = result["details"][key]["folds"]
            same = [f for f in folds if (f["variant"], f["profile_index"]) ==
                    (folds[-1]["variant"], folds[-1]["profile_index"])]
            latest = scope["published_variant"]
            self.assertEqual((latest["folds"], latest["trades"]), (len(same), sum(f["test_trades"] for f in same)))
            self.assertAlmostEqual(latest["net_pnl"], sum(f["test_net_pnl"] for f in same), places=4)

    def test_a_losing_published_variant_is_a_warning(self):
        card = dict(make_card("AAA"), evidence_scope={
            "scope": "rolling_rule", "instrument": "stock", "interval": "15m", "variants": 3, "folds": 4,
            "published_variant": {"folds": 1, "trades": 9, "net_pnl": -120.0}})
        verdict = recommend.evidence_of(card, {"multiple_testing": {"t_stat": 9.0}})
        self.assertTrue(verdict["auto_eligible"])                 # the owner's bar is unchanged
        self.assertIn("published settings", verdict["evidence_warnings"][0])

    def test_trailing_uses_the_entry_atr_like_the_live_engine(self):
        from backend import exits
        from backend.backtest import simulate_bars
        profile = exits.ExitProfile(horizon="scalp", stop_atr=1.0, trail_atr=1.0, flatten="session_close").to_dict()
        bars = [bar(i, 100 + i, 100.6 + i, 99.8 + i, 100.5 + i) for i in range(6)] + [
            bar(6, 105.5, 105.6, 104.0, 104.2), *(bar(i, 104.2, 104.3, 104.1, 104.2) for i in range(7, 10))]
        plan = {"primary": "rsi", "votes": {"rsi": [1] * 10}, "atrs": [1.0] + [5.0] * 9, "exit_profile": profile}
        live = simulate_bars(bars, request(target_atr=0), dict(plan, live_rules=True))["trades"][0]
        self.assertEqual((live["exit_reason"], live["exit_time"]), ("trailing_stop", bars[6]["timestamp"]))
        loose = simulate_bars(bars, request(target_atr=0), plan)["trades"][0]
        self.assertNotEqual(loose["exit_time"], bars[6]["timestamp"])


class AtrWarmUpTests(unittest.TestCase):
    """AS-5: the sweep and the live engine call the ATR ready on the same bar, with the same value."""

    def both(self, bars, period):
        swept = sweep._series_cache(bars, (), request(atr_period=period))["atrs"]
        live = [risk.average_true_range(*([b[key] for b in bars[:i + 1]] for key in ("high", "low", "close")), period)
                for i in range(len(bars))]
        return swept, live

    def test_fourteen_bars_are_not_enough_and_the_fifteenth_is(self):
        swept, live = self.both([bar(i, 100, 101, 99, 100) for i in range(15)], 14)
        self.assertEqual(swept, live)
        self.assertEqual(swept, [None] * 14 + [2.0])

    def test_both_agree_on_every_bar(self):
        for period in (2, 5, 14):
            with self.subTest(period=period):
                swept, live = self.both(PLANTED[:60], period)
                self.assertEqual([v is None for v in swept], [v is None for v in live])
                self.assertEqual(swept.index(next(v for v in swept if v is not None)), period)
                for a, b in zip(swept[period:], live[period:]):
                    self.assertAlmostEqual(a, b, places=9)
        self.assertEqual(backtest.atr_series([], 14, live_rules=True), [])

    def test_a_default_backtest_keeps_its_earlier_warm_up(self):
        """backend/backtest.py promises that default requests reproduce earlier results exactly."""
        self.assertEqual(backtest.atr_series([bar(i, 100, 101, 99, 100) for i in range(14)], 14), [None] * 13 + [2.0])


class QuoteEvidenceTests(unittest.TestCase):
    """AS-13: a bad quote is not an absent quote, and a corrected quote is new evidence."""

    VOTES = [1, 0, 0, 0, 0, 0, 0, 0]

    def result(self, horizon="intraday", **quote):
        bars = [bar(i, 100, 100.4, 99.8, 100, **(quote if i == 0 else {})) for i in range(8)]
        return run_with_votes(bars, self.VOTES, request(horizon=horizon, exec_delay_ms=0))

    def test_crossed_and_one_sided_quotes_are_refused_like_the_live_gate(self):
        for label, quote in (("crossed", dict(bid=100.2, ask=100.0)), ("no ask", dict(bid=99.9, ask=None)),
                             ("no bid", dict(bid=None, ask=100.1)), ("zero bid", dict(bid=0, ask=100.1))):
            with self.subTest(label):
                result = self.result(**quote)
                self.assertEqual((result["trades"], result["entry_quotes"]),
                                 ([], {"recorded": 0, "assumed": 0, "refused": 1}))
                self.assertIn("quote", result["skipped"][0]["reason"])
        self.assertEqual(self.result(bid=None, ask=None)["entry_quotes"]["assumed"], 1)

    def test_a_locked_quote_is_a_recorded_zero_spread(self):
        """A valid locked quote (bid = ask) passes the live gate, so its measured spread is zero, not assumed."""
        locked, absent = self.result(bid=100.0, ask=100.0), self.result()
        self.assertEqual(locked["entry_quotes"], {"recorded": 1, "assumed": 0, "refused": 0})
        self.assertEqual(absent["entry_quotes"], {"recorded": 0, "assumed": 1, "refused": 0})
        costs = backtest._Costs(request(slippage_bps=2, commission_per_share=0.01))
        fill = backtest._fill(costs, "buy", 100.0, 10, {"bid": 100.0, "ask": 100.0, "high": 100.0, "low": 100.0})
        self.assertEqual((fill["quote"], fill["spread_cost"]), ("recorded", 0))
        self.assertAlmostEqual(fill["price"], 100.02)                              # slippage is still charged
        self.assertAlmostEqual(fill["slippage_cost"], 0.2)
        self.assertAlmostEqual(fill["commission"], 0.1)
        sold = backtest._fill(costs, "sell", 100.0, 10, {"bid": 100.0, "ask": 100.0, "high": 100.0, "low": 100.0})
        self.assertGreater(sold["fees"], 0)
        self.assertEqual(costs.half_spread(100.0, {"bid": 0.0, "ask": 0.0})[1], "assumed")   # not a valid quote

    def test_corrected_quotes_and_opens_rerun_a_checkpointed_unit(self):
        base = [{**b, "bid": b["close"] - 0.01, "ask": b["close"] + 0.01} for b in PLANTED[:300]]
        wide, opened = deepcopy(base), deepcopy(base)
        wide[250]["bid"], wide[250]["ask"] = wide[250]["close"] - 1, wide[250]["close"] + 1
        opened[250]["open"] += 0.01
        prints = {sweep._fingerprint(bars) for bars in (base, wide, opened)}
        self.assertEqual(len(prints), 3)
        self.assertEqual(sweep._fingerprint(deepcopy(base)), sweep._fingerprint(base))

    def test_a_rule_change_never_reuses_an_old_checkpoint(self):
        run = lambda: sweep.run_sweep(["TST"], ["swing"], bars_for=lambda s, h, i: PLANTED[:300], now=NOW, **SMALL)  # noqa: E731
        first = run()["config_hash"]
        with mock.patch.object(sweep, "ENGINE_RULES", sweep.ENGINE_RULES + 1):
            self.assertNotEqual(run()["config_hash"], first)


if __name__ == "__main__":
    unittest.main()
