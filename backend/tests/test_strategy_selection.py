"""Prompt 78 E: Tier-2 per-ticker strategy selection and the multi-strategy Tier-1 claim. Temporary databases, fake
AI router results and patched indicator outputs only; no network and no model calls."""
import asyncio
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pydantic import BaseModel, ValidationError

from backend import database, decisions, main, paper_automation as pa, recommend, run_handoff, strategy_selection as sel
from backend.decisions import SnapshotRequest
from backend.paper import transaction
from backend.tests.test_recommend import make_card, sweep_result
from backend.paper import process_live_account
from backend.tests import test_wave2_automation as wave2
from backend.tests.test_wave2_automation import CLOCK, Case, asgi, trade


@dataclass(frozen=True)
class FakeResult:
    output: BaseModel | None
    provider: str = "deepseek"
    model: str | None = "deepseek-chat"
    fallback: bool = False
    error: str | None = None
    est_cost_usd: float = 0.001


class FakeRouter:
    """Stands in for ai_router.ask_json: returns queued outputs per task and records payloads."""

    def __init__(self, check=None, pick=None, raise_import=False):
        self.check, self.pick, self.raise_import = check, pick, raise_import
        self.calls = []

    async def __call__(self, task, *, instructions, payload, schema, timeout=None):
        self.calls.append((task, payload))
        if self.raise_import:
            raise ImportError("no router")
        raw = self.check if task == "strategy_check" else self.pick
        if raw is None:
            return FakeResult(None, provider="none", model=None, fallback=True, error="all routes failed")
        provider = "deepseek" if task == "strategy_check" else "openai"
        return FakeResult(schema.model_validate(raw), provider=provider, model=f"{provider}-model")


def card(strategy, *, passed=True, symbol="AAPL", interval="1m", horizon="scalp", params=None):
    built = make_card(symbol=symbol, strategy=strategy, interval=interval, horizon=horizon,
                      win=30.0 if passed else 10.0, loss=-15.0)
    built["params"] = params or {}
    return built


def seed_cards(db, cards):
    recommend.save_sweep(db, sweep_result(cards))


def check(fits, regime="trend", catalyst="clear"):
    return {"regime": regime, "catalyst": catalyst, "summary": "Trend day.",
            "candidates": [{"strategy": name, "fit": fit, "reason": f"{name} fits"} for name, fit in fits.items()]}


def run(coro):
    return asyncio.run(coro)


class SelectionCase(Case):
    def setUp(self):
        super().setUp()
        sel._ACTIVE.clear()
        sel._PREVIEW.clear()

    def select(self, router, **kwargs):
        kwargs.setdefault("symbol", "AAPL")
        kwargs.setdefault("horizon", "scalp")
        kwargs.setdefault("interval", "1m")
        return run(sel.select(self.db, ask=router, now=CLOCK, **kwargs))


class CandidateTests(SelectionCase):
    def test_candidates_cover_every_runnable_strategy_with_rescored_scorecards(self):
        seed_cards(self.db, [card("ema_cross", params={"ema_cross": {"short": 8, "long": 30}}),
                             card("rsi", passed=False, params={"rsi": {"period": 7}})])
        candidates = sel.build_candidates(self.db, "AAPL", "scalp", "1m")
        names = [c["strategy"] for c in candidates]
        self.assertEqual(names, sel.candidate_names())
        self.assertNotIn("ai", names)
        self.assertEqual(len(names), len(set(names)))           # sma_cross / ema_cross aliases folded
        by = {c["strategy"]: c for c in candidates}
        self.assertTrue(by["ema"]["passed"])
        self.assertEqual(by["ema"]["params"], {"short": 8, "long": 30})
        self.assertIs(by["rsi"]["passed"], False)
        self.assertEqual(by["rsi"]["params"]["period"], 7)
        self.assertIsNone(by["macd"]["passed"])                  # untested
        self.assertTrue(by["rsi"]["scorecard"]["failing_checks"])

    def test_stored_params_outside_bounds_make_the_candidate_ineligible(self):
        seed_cards(self.db, [card("ema_cross", params={"ema_cross": {"short": 90, "long": 30}})])
        ema = next(c for c in sel.build_candidates(self.db, "AAPL", "scalp", "1m") if c["strategy"] == "ema")
        self.assertFalse(ema["params_ok"])
        self.assertFalse(ema["passed"])

    def test_spec_for_uses_the_registry_family_the_sweep_scored(self):
        self.assertEqual(sel.spec_for("sma", None)["settings"], {"sma_cross": {"short": 20, "long": 50}})
        self.assertEqual(sel.spec_for("ema", {"short": 8, "long": 30})["components"], ["ema_cross"])
        self.assertEqual(sel.spec_for("MACD+RSI", None), "MACD+RSI")


class SelectTests(SelectionCase):
    def setUp(self):
        super().setUp()
        seed_cards(self.db, [card("ema_cross"), card("macd", params={"macd": {"fast": 8, "slow": 21, "signal": 5}}),
                             card("rsi", passed=False)])

    def test_no_ai_router_falls_back_to_best_passing_scorecards(self):
        router = FakeRouter(raise_import=True)
        result = self.select(router)
        self.assertEqual(result["source"], "deterministic")
        self.assertTrue(result["fallback"])
        self.assertEqual(result["status"], "active")
        self.assertEqual({m["strategy"] for m in result["active"]}, {"ema", "macd"})
        self.assertEqual(result["check"]["provider"], "none")

    def test_router_with_no_output_falls_back(self):
        result = self.select(FakeRouter(check=None))
        self.assertEqual(result["source"], "deterministic")
        self.assertIn("all routes failed", result["error"])

    def test_ai_check_and_pick_choose_from_passing_shortlist_only(self):
        router = FakeRouter(check=check({"ema": 0.7, "macd": 0.9, "rsi": 0.95, "bogus": 1.0}),
                            pick={"strategies": [{"strategy": "rsi"}, {"strategy": "macd"}, {"strategy": "nope"},
                                                 {"strategy": "macd"}], "rationale": "MACD fits the trend."})
        result = self.select(router)
        self.assertEqual([task for task, _ in router.calls], ["strategy_check", "strategy_pick"])
        self.assertEqual(result["source"], "ai")
        self.assertEqual([m["strategy"] for m in result["active"]], ["macd"])     # failing rsi and junk dropped
        self.assertEqual(result["active"][0]["params"], {"fast": 8, "slow": 21, "signal": 5})   # scorecard params
        self.assertEqual((result["check"]["provider"], result["pick"]["provider"]), ("deepseek", "openai"))
        self.assertEqual((result["regime"], result["catalyst"]), ("trend", "clear"))
        fits = {c["strategy"]: c["fit"] for c in result["candidates"]}
        self.assertEqual(fits["rsi"], 0.95)
        self.assertNotIn("bogus", fits)
        shortlist = [item["strategy"] for item in router.calls[1][1]["shortlist"]]
        self.assertEqual(set(shortlist), {"ema", "macd"})
        self.assertAlmostEqual(result["est_cost_usd"], 0.002)

    def test_payloads_carry_no_account_profile_or_key_fields(self):
        router = FakeRouter(check=check({"ema": 0.8, "macd": 0.8}), pick={"strategies": [{"strategy": "ema"}]})
        self.select(router)
        text = json.dumps([payload for _, payload in router.calls]).lower()
        for forbidden in ("book", "profile", "account", "api_key", "token", "cash", "equity"):
            self.assertNotIn(f'"{forbidden}', text)

    def test_pick_returning_no_valid_strategy_uses_the_check_top_set(self):
        router = FakeRouter(check=check({"ema": 0.9, "macd": 0.6}), pick={"strategies": [{"strategy": "rsi"}]})
        result = self.select(router)
        self.assertEqual([m["strategy"] for m in result["active"]], ["ema", "macd"])
        self.assertTrue(result["fallback"])
        self.assertTrue(result["pick"]["fallback"])

    def test_pick_is_skipped_when_the_check_keeps_the_top_set_and_the_pick_is_fresh(self):
        previous = FakeRouter(check=check({"ema": 0.9, "macd": 0.8}),
                              pick={"strategies": [{"strategy": "ema"}]})
        current = self.select(previous)
        router = FakeRouter(check=check({"ema": 0.9, "macd": 0.8}), pick={"strategies": [{"strategy": "ema"}]})
        result = self.select(router, current=current, last_pick_at=CLOCK - timedelta(minutes=20))
        self.assertEqual([task for task, _ in router.calls], ["strategy_check"])
        self.assertEqual([m["strategy"] for m in result["active"]], ["ema"])
        # Top set changed -> re-pick; stale pick (over an hour) -> re-pick.
        router = FakeRouter(check=check({"ema": 0.9, "macd": 0.1}), pick={"strategies": [{"strategy": "ema"}]})
        self.select(router, current=current, last_pick_at=CLOCK - timedelta(minutes=20))
        self.assertEqual([task for task, _ in router.calls], ["strategy_check", "strategy_pick"])
        router = FakeRouter(check=check({"ema": 0.9, "macd": 0.8}), pick={"strategies": [{"strategy": "ema"}]})
        self.select(router, current=current, last_pick_at=CLOCK - timedelta(minutes=61))
        self.assertEqual(len(router.calls), 2)

    def test_at_most_three_active(self):
        seed_cards(self.db, [card("vwap"), card("adx", params={"adx": {"threshold": 25}}), card("orb")])
        router = FakeRouter(check=check({n: 0.9 for n in ("ema", "macd", "vwap", "adx", "orb")}),
                            pick={"strategies": [{"strategy": n} for n in ("ema", "macd", "vwap", "adx", "orb")]})
        self.assertEqual(len(self.select(router)["active"]), 3)
        self.assertEqual(len(sel.deterministic(sel.build_candidates(self.db, "AAPL", "scalp", "1m"), symbol="AAPL",
                                               horizon="scalp", interval="1m", reason="x")["active"]), 3)


class PassBarTests(SelectionCase):
    def test_nothing_passing_is_watch_only_with_the_best_failing_proposal(self):
        seed_cards(self.db, [card("rsi", passed=False), card("macd", passed=False)])
        router = FakeRouter(check=check({"rsi": 0.9, "macd": 0.9}), pick={"strategies": [{"strategy": "rsi"}]})
        result = self.select(router)
        self.assertEqual([task for task, _ in router.calls], ["strategy_check"])     # nothing passes -> no pick
        self.assertEqual(result["status"], "awaiting_confirmation")
        self.assertEqual(result["active"], [])
        self.assertEqual(len(result["proposal"]), 1)
        self.assertIs(result["proposal"][0]["passed"], False)
        self.assertTrue(result["proposal"][0]["failing_checks"])

    def test_untested_ticker_proposes_ema_without_ai(self):
        result = self.select(FakeRouter(raise_import=True))
        self.assertEqual(result["status"], "awaiting_confirmation")
        self.assertEqual(result["proposal"][0]["strategy"], "ema")
        self.assertTrue(result["proposal"][0]["untested"])

    def test_owner_confirmed_strategy_stays_active_while_nothing_passes(self):
        seed_cards(self.db, [card("rsi", passed=False)])
        current = {"status": "active", "source": "owner", "active": [{"strategy": "rsi", "label": "RSI"}]}
        result = self.select(FakeRouter(raise_import=True), current=current)
        self.assertEqual((result["status"], result["source"]), ("active", "owner"))
        self.assertEqual(result["active"][0]["strategy"], "rsi")


class StartAndConfirmTests(SelectionCase):
    def start_auto(self, **settings):
        return pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", symbols=["AAPL", "MSFT"], book="live",
                                                               selection="auto", horizon="scalp", **settings))

    def test_start_writes_a_deterministic_selection_per_ticker_before_any_claim(self):
        seed_cards(self.db, [card("ema_cross"), card("rsi", passed=False, symbol="MSFT")])
        state = self.start_auto()
        run_id = state["run"]["id"]
        self.assertEqual(state["run"]["strategy"], pa.AUTO_STRATEGY_ID)
        self.assertEqual(state["run"]["selection"], "auto")
        self.assertTrue(state["run"]["ai_review"])
        by = {s["symbol"]: s["selection"] for s in state["symbols"]}
        self.assertEqual(by["AAPL"]["status"], "active")
        self.assertEqual(by["AAPL"]["active"][0]["strategy"], "ema")
        self.assertEqual(by["MSFT"]["status"], "awaiting_confirmation")
        self.assertEqual(by["MSFT"]["proposal"][0]["strategy"], "rsi")
        rows = self.rows("SELECT symbol, trigger, source FROM strategy_selections WHERE run=?", run_id)
        self.assertEqual({(r["symbol"], r["trigger"]) for r in rows}, {("AAPL", "start"), ("MSFT", "start")})
        self.assertEqual(self.rows("SELECT mode FROM run_symbols WHERE run=?", run_id)[0]["mode"], "openai")
        # Owner confirms the failing proposal later; only the current proposal is accepted.
        with self.assertRaises(ValueError):
            sel.confirm(self.db, run_id, "MSFT", "macd")
        confirmed = sel.confirm(self.db, run_id, "MSFT", "rsi")
        self.assertEqual((confirmed["status"], confirmed["source"]), ("active", "owner"))
        self.assertEqual(sel.current(self.db, run_id, "MSFT")["active"][0]["strategy"], "rsi")

    def test_confirmation_key_pins_the_reviewed_proposal(self):
        # Prompt 97 review: the same family and settings can trade differently once a card of the run's own interval
        # appears (state entry and its exit profile instead of crossover entry and the default exits).
        seed_cards(self.db, [card("rsi", passed=False, symbol="MSFT", interval="5m")])
        run_id = self.start_auto()["run"]["id"]

        def key(state):
            with closing(sqlite3.connect(self.db)) as connection:
                connection.row_factory = sqlite3.Row
                return sel.proposal_key(state, sel.run_context(connection, run_id))

        def set_run(sql, *values):
            with transaction(self.db) as connection:
                connection.execute(sql, values)

        reviewed = sel.current(self.db, run_id, "MSFT")
        reviewed_key = key(reviewed)
        self.assertEqual(reviewed["proposal"][0]["entry_rule"], "edge")
        with closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            self.assertEqual(sel.public(reviewed, sel.run_context(connection, run_id))["proposal_key"], reviewed_key)
        routine = self.select(FakeRouter(raise_import=True), symbol="MSFT", current=reviewed)
        self.assertEqual(key(routine), reviewed_key)                           # an unchanged check keeps the key
        self.assertEqual(key({**reviewed, "proposal": [{**reviewed["proposal"][0], "fit": 0.1}]}), reviewed_key)
        seed_cards(self.db, [card("rsi", passed=False, symbol="MSFT", interval="5m"),
                             card("rsi", passed=False, symbol="MSFT", interval="1m")])
        changed = self.select(FakeRouter(raise_import=True), symbol="MSFT", current=reviewed)
        self.assertEqual(changed["proposal"][0]["strategy"], "rsi")
        self.assertEqual(changed["proposal"][0]["entry_rule"], "state")
        self.assertNotEqual(key(changed), reviewed_key)
        with transaction(self.db) as connection:
            stored = sel.insert(connection, run_id, changed, trigger="owner", previous=reviewed)
        sel.remember(run_id, "MSFT", stored)
        with self.assertRaisesRegex(ValueError, "changed since you reviewed it"):
            sel.confirm(self.db, run_id, "MSFT", "rsi", reviewed_key=reviewed_key)
        fresh_key = key(stored)
        # The portfolio's risk level is set apart from the run settings; changing it also needs fresh consent.
        set_run("INSERT INTO paper_risk VALUES (?, 'aggressive') ON CONFLICT(book) DO UPDATE SET level=excluded.level",
                "live")
        with self.assertRaisesRegex(ValueError, "changed since you reviewed it"):
            sel.confirm(self.db, run_id, "MSFT", "rsi", reviewed_key=fresh_key)
        fresh_key = key(stored)
        # A settings edit (or resume) gives a new key, and a proposal checked before it, or in the same second, is
        # refused even with the new key: it was made for other settings.
        checked = datetime.fromisoformat(stored["chosen_at"])
        set_run("UPDATE paper_automation_runs SET resumed_at=? WHERE id=?",
                (checked + timedelta(seconds=5)).isoformat(timespec="microseconds"), run_id)
        with self.assertRaisesRegex(ValueError, "changed since you reviewed it"):
            sel.confirm(self.db, run_id, "MSFT", "rsi", reviewed_key=fresh_key)
        with self.assertRaisesRegex(ValueError, "run settings changed"):
            sel.confirm(self.db, run_id, "MSFT", "rsi", reviewed_key=key(stored))
        set_run("UPDATE paper_automation_runs SET resumed_at=? WHERE id=?",
                checked.replace(microsecond=400000).isoformat(timespec="microseconds"), run_id)
        with self.assertRaisesRegex(ValueError, "run settings changed"):
            sel.confirm(self.db, run_id, "MSFT", "rsi", reviewed_key=key(stored))
        set_run("UPDATE paper_automation_runs SET resumed_at=? WHERE id=?",
                (checked - timedelta(seconds=1)).isoformat(timespec="microseconds"), run_id)
        approved = key(stored)
        confirmed = sel.confirm(self.db, run_id, "MSFT", "rsi", reviewed_key=approved)
        self.assertEqual((confirmed["status"], confirmed["source"]), ("active", "owner"))
        self.assertIsNone(key(confirmed))
        # The receipt names the exact proposal approved, so a lost response can be settled against it.
        self.assertEqual(sel.public(confirmed)["active"][0]["proposal_key"], approved)
        with self.assertRaisesRegex(ValueError, "no longer waits"):
            sel.confirm(self.db, run_id, "MSFT", "rsi", reviewed_key=approved)

    def test_confirmation_key_binds_the_run_its_tickers_and_the_overnight_policy(self):
        seed_cards(self.db, [card("rsi", passed=False, symbol="MSFT")])
        run_id = self.start_auto()["run"]["id"]
        state = sel.current(self.db, run_id, "MSFT")

        def key(env=None):
            with patch.dict(os.environ, env or {}), closing(sqlite3.connect(self.db)) as connection:
                connection.row_factory = sqlite3.Row
                return sel.proposal_key(state, sel.run_context(connection, run_id))

        reviewed = key()
        self.assertEqual(key(), reviewed)
        self.assertNotEqual(key(env={"INVEST_ALLOW_OVERNIGHT": "1"}), reviewed)
        self.assertNotEqual(key(env={"INVEST_DISABLE_OVERNIGHT": "1"}), reviewed)
        # Another run with the same settings version never shares the key.
        with closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            context = sel.run_context(connection, run_id)
        self.assertNotEqual(sel.proposal_key(state, {**context, "run": "another-run"}), reviewed)
        # MSFT as a scanner-managed ticker with an admission generation. Unrelated scanner history (the change log
        # keeps 24 entries) never moves its key.
        def membership(generation, changes=()):
            with transaction(self.db) as connection:
                connection.execute("""INSERT INTO scanner_membership (run, managed_json, streaks_json, changes_json)
                                      VALUES (?, '["MSFT"]', ?, ?) ON CONFLICT(run) DO UPDATE SET
                                      managed_json=excluded.managed_json, streaks_json=excluded.streaks_json,
                                      changes_json=excluded.changes_json""",
                                   (run_id, json.dumps({"_admitted": {"MSFT": generation}} if generation else {}),
                                    json.dumps(list(changes))))

        membership("2026-12-29T15:00:00+00:00|7", [{"symbol": "MSFT", "action": "added", "at": "2026-12-29T15:00:00+00:00"}])
        reviewed = key()
        membership("2026-12-29T15:00:00+00:00|7", [{"symbol": f"T{index}", "action": "added", "at": "2026-12-29T16:00:00+00:00"}
                                                     for index in range(30)])
        self.assertEqual(key(), reviewed)
        # A scanner removal between the review and the confirmation is refused; a readmission is a new generation
        # and needs fresh consent, whatever the change log still shows.
        with transaction(self.db) as connection:
            row = connection.execute("SELECT * FROM run_symbols WHERE run=? AND ticker='MSFT'", (run_id,)).fetchone()
            connection.execute("DELETE FROM run_symbols WHERE run=? AND ticker='MSFT'", (run_id,))
        with self.assertRaisesRegex(ValueError, "no longer part of this run"):
            sel.confirm(self.db, run_id, "MSFT", "rsi", reviewed_key=reviewed)
        with transaction(self.db) as connection:
            connection.execute("INSERT INTO run_symbols VALUES (?,?,?)", tuple(row))
        membership("2026-12-29T17:00:00+00:00|9")
        with self.assertRaisesRegex(ValueError, "changed since you reviewed it"):
            sel.confirm(self.db, run_id, "MSFT", "rsi", reviewed_key=reviewed)
        self.assertEqual(sel.confirm(self.db, run_id, "MSFT", "rsi", reviewed_key=key())["source"], "owner")

    def test_confirmation_sent_with_start_activates_the_proposal(self):
        seed_cards(self.db, [card("rsi", passed=False, symbol="MSFT")])
        state = self.start_auto(confirmed={"MSFT": "rsi", "AAPL": "macd"})
        by = {s["symbol"]: s["selection"] for s in state["symbols"]}
        self.assertEqual((by["MSFT"]["status"], by["MSFT"]["source"]), ("active", "owner"))
        self.assertEqual(by["AAPL"]["status"], "awaiting_confirmation")       # macd was not the proposal

    def test_auto_request_validation_and_ai_review_requirements(self):
        with self.assertRaises(ValidationError):
            pa.AutomationStart(symbol="AAPL", selection="auto", strategy="rsi")
        with self.assertRaises(ValidationError):
            pa.AutomationStart(symbol="AAPL", confirmed={"AAPL": "rsi"})
        with self.assertRaisesRegex(ValueError, "AI scanner requires AI trade review"):
            self.start_auto(ai_review=False, scanner=True)
        with self.assertRaisesRegex(ValueError, "Options automation requires a live run with AI trade review"):
            self.start_auto(ai_review=False, options=True)
        state = self.start_auto(ai_review=False)
        self.assertFalse(state["run"]["ai_review"])
        self.assertEqual(self.rows("SELECT mode FROM run_symbols WHERE run=?", state["run"]["id"])[0]["mode"], "auto")

    def test_preview_cache_is_reused_at_start(self):
        seed_cards(self.db, [card("ema_cross"), card("macd")])
        router = FakeRouter(check=check({"ema": 0.2, "macd": 0.9}), pick={"strategies": [{"strategy": "macd"}],
                                                                            "rationale": "MACD."})
        preview = run(sel.preview(self.db, ["AAPL"], horizon="scalp", interval="1m", use_ai=True, ask=router))
        self.assertEqual(preview["items"][0]["active"][0]["strategy"], "macd")
        state = pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book="live", selection="auto",
                                                                horizon="scalp"))
        selection = state["symbols"][0]["selection"]
        self.assertEqual((selection["source"], selection["active"][0]["strategy"]), ("ai", "macd"))

    def test_preview_is_book_scoped_and_refreshed_after_scorecards_change(self):
        seed_cards(self.db, [card("ema_cross")])
        router = FakeRouter(check=check({"ema": 0.9}), pick={"strategies": [{"strategy": "ema"}]})
        run(sel.preview(self.db, ["AAPL"], horizon="scalp", interval="1m", use_ai=True, ask=router, book="first"))
        [other_book] = sel.start_results(self.db, ["AAPL"], horizon="scalp", interval="1m", book="other")
        self.assertEqual(other_book["source"], "deterministic")
        seed_cards(self.db, [card("ema_cross", passed=False)])
        [changed] = sel.start_results(self.db, ["AAPL"], horizon="scalp", interval="1m", book="first")
        self.assertEqual(changed["status"], "awaiting_confirmation")

    def test_restore_includes_exact_saved_ema_parameters(self):
        pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book="live", strategy="ema",
                                                        params={"short": 8, "long": 30}))
        with pa._reader(self.db) as c:
            saved = run_handoff.settings(c, "live")
        self.assertEqual((saved["strategy"], saved["params"]), ("ema", {"short": 8, "long": 30}))

    def test_handoff_restore_fields_for_auto_and_legacy_runs(self):
        pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book="live", mode="openai"))
        with closing(sqlite3.connect(self.db)) as c:
            c.row_factory = sqlite3.Row
            legacy = run_handoff.settings(c, "live")
        self.assertTrue(legacy["ai_review"])
        self.assertIsNone(legacy["selection"])
        self.start_auto(ai_review=False)
        with closing(sqlite3.connect(self.db)) as c:
            c.row_factory = sqlite3.Row
            saved = run_handoff.settings(c, "live")
        self.assertEqual((saved["selection"], saved["ai_review"], saved["interval"]), ("auto", False, "1m"))


class CadenceTests(SelectionCase):
    def test_due_at_start_then_every_recheck_and_on_owner_request(self):
        supervisor = sel.SelectionSupervisor()
        runs = [{"id": "r1", "symbols": ["AAPL"], "selection": "auto", "interval": "1m", "horizon": "scalp"},
                {"id": "legacy", "symbols": ["SPY"], "selection": None, "interval": "1m"}]
        with patch.object(sel, "current", lambda db, run_id, symbol, connection=None: None):
            due = supervisor.due(self.db, runs, CLOCK)
            self.assertEqual([(r["id"], s, w) for r, s, w in due], [("r1", "AAPL", False)])
            supervisor.state[("r1", "AAPL")]["last_check"] = CLOCK
            self.assertEqual(supervisor.due(self.db, runs, CLOCK + timedelta(minutes=29)), [])
            self.assertEqual(len(supervisor.due(self.db, runs, CLOCK + timedelta(minutes=30))), 1)
            supervisor.request("r1")
            due = supervisor.due(self.db, runs, CLOCK + timedelta(minutes=1))
            self.assertEqual([(s, w) for _, s, w in due], [("AAPL", True)])
            supervisor.state[("r1", "AAPL")]["busy"] = True
            self.assertEqual(supervisor.due(self.db, runs, CLOCK + timedelta(hours=2)), [])
            self.assertEqual(supervisor.due(self.db, [], CLOCK), [])
            self.assertEqual(supervisor.state, {})

    def test_stop_and_due_drop_cached_states_of_runs_no_longer_enabled(self):
        seed_cards(self.db, [card("ema_cross")])
        first = pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book="live", selection="auto",
                                                                horizon="scalp"))["run"]["id"]
        self.assertIn((first, "AAPL"), sel._ACTIVE)
        pa.stop_automation(self.db, first)
        sel.forget(first)       # automation_state re-reads the stopped run's row; due() prunes it again
        self.assertNotIn((first, "AAPL"), sel._ACTIVE)
        sel.remember("gone", "MSFT", {"active": []})
        sel.SelectionSupervisor().due(self.db, [], CLOCK)
        self.assertNotIn(("gone", "MSFT"), sel._ACTIVE)
        self.assertEqual(sel.current(self.db, first, "AAPL")["active"][0]["strategy"], "ema")

    def test_recheck_interval_is_configurable_and_clamped(self):
        for raw, expected in (("", 30), ("45", 45), ("1", 10), ("9999", 240), ("junk", 30)):
            with patch.dict(os.environ, {sel.RECHECK_ENV: raw}):
                self.assertEqual(sel.recheck_minutes(), expected)
        with patch.dict(os.environ, {sel.RECHECK_ENV: "30"}):
            self.assertEqual(sel.calls_per_hour(4), {"per_ticker": 3, "total": 12, "recheck_minutes": 30,
                                                     "review_calls_per_signal": 2})

    def test_supervisor_task_records_ai_selection_and_restart_reads_it(self):
        seed_cards(self.db, [card("ema_cross"), card("macd")])
        state = pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book="live", selection="auto",
                                                                horizon="scalp"))
        run_id = state["run"]["id"]
        router = FakeRouter(check=check({"ema": 0.1, "macd": 0.9}), pick={"strategies": [{"strategy": "macd"}],
                                                                            "rationale": "MACD leads."})
        supervisor = sel.SelectionSupervisor(ask=router)

        async def go():
            runs = [{"id": run_id, "symbols": ["AAPL"], "selection": "auto", "interval": "1m", "horizon": "scalp"}]
            supervisor.schedule(self.db, supervisor.due(self.db, runs))
            await asyncio.gather(*supervisor.tasks)
        run(go())
        current = sel.current(self.db, run_id, "AAPL")
        self.assertEqual((current["source"], current["trigger"]), ("ai", "schedule"))
        self.assertEqual(current["active"][0]["strategy"], "macd")
        sel._ACTIVE.clear()                     # backend restart: one indexed read restores it
        self.assertEqual(sel.current(self.db, run_id, "AAPL")["active"][0]["strategy"], "macd")
        self.assertEqual(len(sel.history(self.db, run_id)), 2)


class DecisionRuleTests(unittest.TestCase):
    def test_conflicts_pyramiding_primary_and_entry_strategy_rules(self):
        decide = pa.auto_decision
        self.assertEqual(decide({"ema": "up", "macd": None}, ["ema", "macd"])["direction"], "up")
        conflict = decide({"ema": "up", "macd": "down"}, ["ema", "macd"])
        self.assertIsNone(conflict["direction"])
        self.assertTrue(conflict["conflict"])
        self.assertIn("Conflicting", conflict["reason"])
        # Options: a flat down edge can open a put; the conflict rule is symmetric.
        self.assertEqual(decide({"ema": "down"}, ["ema"], options=True)["direction"], "down")
        self.assertIsNone(decide({"ema": "down", "macd": "up"}, ["ema", "macd"], options=True)["direction"])
        self.assertIsNone(decide({"ema": "down"}, ["ema"])["direction"])                  # shares, flat
        # A falling signal cannot sell manually held shares.
        self.assertEqual(decide({"ema": "down"}, ["ema", "macd"], shares=5)["skip_category"], "unmanaged_holding")
        self.assertIsNone(decide({"macd": "down"}, ["ema", "macd"], shares=5)["direction"])
        self.assertIsNone(decide({"ema": "down", "macd": "up"}, ["ema", "macd"], shares=5)["direction"])
        # Managed position: no pyramiding; exits follow the entry strategy even when it is no longer active.
        held = [{"strategy": "ema", "profile": False, "direction": "long"}]
        self.assertIsNone(decide({"macd": "up"}, ["macd"], managed=held, shares=5)["direction"])
        self.assertIsNone(decide({"macd": "down"}, ["macd"], managed=held, shares=5)["direction"])
        out = decide({"ema": "down", "macd": "up"}, ["macd"], managed=held, shares=5)
        self.assertEqual((out["direction"], out["fired"], out["exit"]), ("down", ["ema"], True))
        put = [{"strategy": "ema", "profile": False, "direction": "short"}]
        self.assertEqual(decide({"ema": "up"}, ["ema"], managed=put, options=True)["direction"], "up")
        profile = [{"strategy": "ema", "profile": True, "direction": "long"}]
        self.assertIsNone(decide({"ema": "down"}, ["ema"], managed=profile, shares=5)["direction"])
        self.assertIn("Watch-only", decide({}, [])["reason"])


class ClaimBase(SelectionCase):
    """Auto-run helpers: 40 recorded AAPL minutes, patched per-strategy states and one claim per call."""

    def setUp(self):
        super().setUp()
        self.now = CLOCK.replace(second=0, microsecond=0)
        self.start_at = self.now - timedelta(minutes=40)
        prices = [100 + 0.1 * i for i in range(40)]
        for minute, price in enumerate(prices):
            at = self.start_at + timedelta(minutes=minute, seconds=5)
            trade(self.db, "AAPL", price, at)
        trade(self.db, "AAPL", 104.0, CLOCK - timedelta(seconds=1))          # fresh Level 1 for the entry gate
        self.states = {}

    def fake(self, spec, bars):
        name = spec["name"] if isinstance(spec, dict) else spec
        return {"strategy": name, "signal": self.states.get(name, 0), "score": 0.0, "ready": True, "regime": "trend",
                "votes": {}, "reasons": [f"{name} fake"]}

    def auto_run(self, active, ai_review=False, horizon="scalp"):
        state = pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book="live", selection="auto",
                                                                horizon=horizon, ai_review=ai_review))
        run_id = state["run"]["id"]
        with transaction(self.db) as c:
            c.execute("UPDATE paper_automation_runs SET started_at=? WHERE id=?", (self.start_at.isoformat(), run_id))
        self.set_active(run_id, active)
        return run_id

    def set_active(self, run_id, active, source="ai"):
        result = {"symbol": "AAPL", "horizon": "scalp", "interval": "1m", "chosen_at": sel._iso(CLOCK),
                  "status": "active", "source": source, "proposal": None, "check": None, "pick": None,
                  "fallback": False, "est_cost_usd": 0.0, "regime": None, "catalyst": None, "rationale": "test",
                  "candidates": [], "features": None, "error": None,
                  "active": [{"strategy": name, "label": sel.strategy_label(name), "params": None, "passed": True}
                             for name in active]}
        sel.record(self.db, run_id, result, trigger="owner")

    def claim(self, run_id, minutes_ago):
        request = SnapshotRequest(symbol="AAPL", timestamp=self.now - timedelta(minutes=minutes_ago))
        with patch.object(pa.indicators, "evaluate_strategy", self.fake):
            return pa.claim_candle(self.db, run_id, request, "Webull")


class ClaimTests(ClaimBase):
    """claim_candle with several active strategies: one job per candle, conflicts, exits after a selection change."""

    def test_reversal_losing_to_stop_cannot_adopt_or_cancel_it(self):
        run = self.auto_run(["ema"], horizon=None)
        self.states = {"ema_cross": 1}
        self.assertEqual(self.claim(run, 6)["status"], "pending")
        trade(self.db, "AAPL", 104, CLOCK + timedelta(seconds=5))
        process_live_account(self.db)
        pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=10))
        original = pa._route_exit

        def competing_stop(db, row, decision, quotes, submit, now, **kwargs):
            self.assertEqual(original(db, row, pa.risk_rules.ExitDecision("exit", "stop_loss"),
                                      quotes, submit, now), "submitted")
            return original(db, row, decision, quotes, submit, now, **kwargs)

        self.states = {"ema_cross": -1}
        with patch.object(pa, "_route_exit", side_effect=competing_stop):
            job = self.claim(run, 5)
        self.assertEqual((job["status"], job["order_id"]), ("skipped", None))
        [position] = self.rows("SELECT exit_order, exit_reason FROM automation_positions WHERE run=?", run)
        self.assertEqual(position["exit_reason"], "stop_loss")
        pa.stop_automation(self.db, run)
        later = CLOCK + timedelta(minutes=15)
        trade(self.db, "AAPL", 100, later)
        with patch.object(wave2, "CLOCK", later):
            process_live_account(self.db)
        self.assertEqual(self.rows("SELECT status FROM paper_orders WHERE id=?", position["exit_order"]),
                         [{"status": "filled"}])

    def test_changed_ema_parameters_keep_the_position_entry_variant(self):
        old = {"short": 8, "long": 30}
        new = {"short": 9, "long": 21}
        held = [{"id": "exact-position", "strategy": "ema", "params": old, "status": "open",
                 "direction": "long", "profile": False}]
        snapshot = {"facts": {"candle_timestamp": "2026-12-15T16:04:00Z", "account": {"shares": 5}},
                    "candles": [], "missing": []}
        states = {8: 1, 9: -1}

        def evaluate(spec, bars):
            state = states[spec["settings"]["ema_cross"]["short"]]
            return {"signal": state, "regime": "trend", "ready": True}

        def evaluate_claim(params, previous):
            selection = {"status": "active", "active": [{"strategy": "ema", "params": params}]}
            return pa._enrich_auto(self.db, snapshot, {}, selection=selection, held=held,
                                   previous=previous, options=False, level="balanced")

        with patch.object(pa, "_finish_enrich"), patch.object(pa.indicators, "evaluate_strategy", evaluate):
            baseline, _, _ = evaluate_claim(old, None)
            updated, cross, _ = evaluate_claim(new, baseline)
            self.assertIsNone(cross)
            states[8] = -1
            _, cross, decision = evaluate_claim(new, updated)
        self.assertEqual((cross, decision["position"]["id"]), ("down", "exact-position"))

    def test_a_blocked_entry_says_why(self):
        """Leftover shares stop every buy of a ticker. The run has to say so, not only "signalled up."."""
        def refused(**change):
            facts = dict({"symbol": "B", "market_data": "real", "account": {"shares": 0}, "close": None}, **change.get("facts", {}))
            snapshot = {"id": "s", "facts": facts, "candles": [], "missing": change.get("missing", [])}
            with patch.object(pa, "_freeze_entry_policy"), patch.object(pa, "_save_snapshot", create=True), \
                    patch.object(pa, "_option_plan", return_value={"reason": "No contract passed the liquidity and freshness gates."}):
                pa._finish_enrich(self.db, snapshot, {"allow_0dte": False, "risk_overrides": {}, "news_mode": "auto"}, {},
                                  change.get("crossover", "up"), options=change.get("options", False), level="balanced",
                                  basis=None, live=True, held=change.get("held", ()))
            self.assertIsNone(facts["allowed_order"])
            return facts.get("entry_blocked")
        self.assertEqual(refused(facts={"account": {"shares": 4}}),
                         "The account already holds 4 B shares that this run did not buy, so it buys nothing more in B.")
        self.assertEqual(refused(facts={"account": {"shares": 1}}, options=True),
                         "The account already holds 1 B share that this run did not buy, so it buys nothing more in B.")
        self.assertEqual(refused(options=True), "No contract passed the liquidity and freshness gates.")
        self.assertEqual(refused(facts={"sizing": {"quantity": 0, "reason": "Risk is smaller than one share."}}),
                         "Risk is smaller than one share.")
        self.assertEqual(refused(missing=["a current quote"]), "Missing: a current quote.")
        self.assertIsNone(refused(crossover=None))
        self.assertIsNone(refused(crossover="down"))

    def test_leftover_shares_block_a_buy_and_the_run_says_so(self):
        run_id = self.auto_run(["ema"])
        self.states = {"ema_cross": 1}
        original = pa._finish_enrich

        def leftover(db, snapshot, *args, **kwargs):
            snapshot["facts"]["account"]["shares"] = 6
            return original(db, snapshot, *args, **kwargs)

        with patch.object(pa, "_finish_enrich", leftover):
            job = self.claim(run_id, 5)
        self.assertEqual(job["status"], "no_order")
        self.assertEqual(job["reason"], "EMA crossover signalled up. The account already holds 6 AAPL shares that this run did not "
                                        "buy, so it buys nothing more in AAPL.")

    def test_two_active_strategies_enter_once_and_claims_stay_idempotent(self):
        run_id = self.auto_run(["ema", "macd"])
        self.states = {"ema_cross": 1, "macd": 1}
        first = self.claim(run_id, 5)
        self.assertEqual(first["status"], "pending", first)
        self.assertIn("EMA crossover + MACD histogram signalled up", first["reason"])
        self.assertEqual(self.claim(run_id, 5), {"status": "already_handled"})
        self.assertEqual(len(self.rows("SELECT 1 FROM paper_automation_jobs WHERE run_id=?", run_id)), 1)
        [position] = self.rows("SELECT * FROM automation_positions WHERE run=?", run_id)
        self.assertEqual(position["entry_strategy"], "ema")
        # Next candle: still up (no edge) and a managed position -> no second entry.
        again = self.claim(run_id, 4)
        self.assertEqual(again["status"], "no_order")
        self.assertEqual(len(self.rows("SELECT 1 FROM automation_positions WHERE run=?", run_id)), 1)
        snapshot = json.loads(self.rows("SELECT snapshot_json FROM decision_snapshots ORDER BY rowid")[0]
                              ["snapshot_json"])
        self.assertEqual(snapshot["facts"]["authorizing"]["strategies"], ["ema", "macd"])
        self.assertEqual(snapshot["facts"]["authorizing"]["direction"], "up")

    def test_conflicting_edges_make_no_entry(self):
        run_id = self.auto_run(["ema", "macd"])
        self.states = {"ema_cross": 1, "macd": -1}
        result = self.claim(run_id, 5)
        self.assertEqual(result["status"], "no_order")
        self.assertIn("Conflicting signals", result["reason"])
        self.assertEqual(self.rows("SELECT 1 FROM automation_positions WHERE run=?", run_id), [])

    def test_profile_position_exits_only_through_the_exit_engine(self):
        run_id = self.auto_run(["ema"])
        self.states = {"ema_cross": 1}
        self.assertEqual(self.claim(run_id, 6)["status"], "pending")
        self.states = {"ema_cross": -1}
        result = self.claim(run_id, 5)
        self.assertEqual(result["status"], "no_order")
        self.assertIn("exit engine", result["reason"])

    def test_exit_follows_entry_strategy_after_selection_change_and_change_never_closes(self):
        run_id = self.auto_run(["ema"], horizon=None)     # fixed exit plan: strategy sells exit the position
        self.states = {"ema_cross": 1}
        self.assertEqual(self.claim(run_id, 6)["status"], "pending")
        trade(self.db, "AAPL", 104.0, CLOCK + timedelta(seconds=5))
        process_live_account(self.db)
        later = CLOCK + timedelta(minutes=4)
        for minute in range(4):
            trade(self.db, "AAPL", 104.0 + minute * 0.1, CLOCK + timedelta(minutes=minute, seconds=20))
        with patch.object(wave2, "CLOCK", later):
            pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=10))
            self.assertEqual(self.rows("SELECT status FROM automation_positions WHERE run=?", run_id)[0]["status"],
                             "open")
            self.set_active(run_id, ["macd"])
            self.assertEqual(self.rows("SELECT status FROM automation_positions WHERE run=?", run_id)[0]["status"],
                             "open")                       # a selection change never closes anything
            self.now = later.replace(second=0, microsecond=0)
            self.states = {"ema_cross": 1, "macd": 1}
            held = self.claim(run_id, 3)          # macd newly selected: seeded; no entry while holding anyway
            self.assertEqual(held["status"], "no_order")
            self.assertIn("EMA crossover", held["reason"])
            self.states = {"ema_cross": -1, "macd": 1}
            exit_job = self.claim(run_id, 2)
            self.assertEqual(exit_job["status"], "pending", exit_job)
            self.assertIn("EMA crossover", exit_job["reason"])
            self.assertEqual(self.rows("SELECT status FROM automation_positions WHERE run=?", run_id)[0]["status"],
                             "exiting")

    def test_newly_selected_strategy_needs_a_fresh_transition(self):
        run_id = self.auto_run(["ema"])
        self.states = {"ema_cross": 0}
        self.assertEqual(self.claim(run_id, 6)["status"], "no_order")
        self.set_active(run_id, ["ema", "macd"])
        self.states = {"ema_cross": 0, "macd": 1}
        self.assertEqual(self.claim(run_id, 5)["status"], "no_order")          # seeded, not an edge
        self.states = {"ema_cross": 0, "macd": 0}
        self.claim(run_id, 4)
        self.states = {"ema_cross": 0, "macd": 1}
        self.assertEqual(self.claim(run_id, 3)["status"], "pending")

    def test_watch_only_ticker_never_enters(self):
        run_id = self.auto_run([])
        with transaction(self.db) as c:
            c.execute("DELETE FROM strategy_selections WHERE run=?", (run_id,))
        sel._ACTIVE.clear()
        self.states = {"ema_cross": 1}
        result = self.claim(run_id, 5)
        self.assertEqual(result["status"], "no_order")

    def test_ai_review_only_on_actionable_edges_and_facts_name_the_strategy(self):
        run_id = self.auto_run(["ema"], ai_review=True)
        self.states = {"ema_cross": 0}
        quiet = self.claim(run_id, 6)
        self.assertEqual(quiet["status"], "no_order")              # no edge: no model call queued
        self.states = {"ema_cross": 1}
        waiting = self.claim(run_id, 5)
        self.assertEqual(waiting["status"], "awaiting_capture")
        facts = waiting["snapshot"]["facts"]
        self.assertEqual(facts["authorizing"]["strategies"], ["ema"])
        self.assertEqual(decisions.authorizing_signal(facts), ("up", "EMA crossover signal"))
        self.assertIn("facts.authorizing", decisions.STRATEGY)
        self.assertNotIn("upward SMA crossover", decisions.STRATEGY)

        captured = {}

        def ask(snapshot, questions, image=None, context=None):
            if context:
                captured["evidence"] = context["recorded_evidence"]
            answers = {decisions.QUESTION_NAME: "buy", "verdict": "accept"}
            return {"answers": [{"type": "choice", "name": q["name"],
                                 "choice": answers.get(q["name"], q["choices"][0]["value"])} for q in questions]}
        final = pa.analyze_candle(self.db, run_id, waiting["id"], pa.AutomationAnalysis(),
                                  lambda db, snapshot_id, image_url=None: decisions.request_decision(
                                      db, snapshot_id, ask=ask, image_url=image_url))
        self.assertIn("EMA crossover signalled up", captured["evidence"])
        self.assertNotIn("SMA", captured["evidence"])
        self.assertEqual(final["status"], "pending", final)       # Python sized and placed the reviewed buy
        [position] = self.rows("SELECT * FROM automation_positions WHERE run=?", run_id)
        self.assertEqual(position["entry_strategy"], "ema")


class ExitContextTests(SelectionCase):
    def test_signal_reversal_reads_the_entry_strategy_state(self):
        run_id, position = self.position()
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET entry_strategy='ema' WHERE id=?", (position["id"],))
            c.execute("INSERT INTO automation_signals VALUES (?, 'AAPL', '2026-12-15T15:59:00Z', 1, ?)",
                      (run_id, json.dumps({"strategy": "auto", "signal": 1, "candle": "2026-12-15T15:59:00Z",
                                           "states": {"ema": -1, "macd": 1}, "regimes": {"ema": "trend"},
                                           "exit_regime": "range"})))
        with closing(sqlite3.connect(self.db)) as reader:
            reader.row_factory = sqlite3.Row
            row = reader.execute("SELECT * FROM automation_positions WHERE id=?", (position["id"],)).fetchone()
            context = pa._profile_context(reader, row, {"entry_candle": "2026-12-15T15:00:00Z", "atr": 1.0}, CLOCK)
        self.assertTrue(context["signal_flipped"])
        self.assertIs(context["regime_ok"], False)


class RouteTests(SelectionCase):
    def setUp(self):
        super().setUp()
        self.feed = patch.object(main.app.state, "feed", type("Feed", (), {"db_path": self.db})(), create=True)
        self.feed.start()

    def tearDown(self):
        self.feed.stop()
        super().tearDown()

    def test_preview_selection_recheck_and_confirm(self):
        seed_cards(self.db, [card("ema_cross"), card("rsi", passed=False, symbol="MSFT")])
        status, body = asgi("POST", "/api/automation/selection/preview",
                            {"symbols": ["AAPL", "MSFT"], "horizon": "scalp", "interval": "1m"})
        self.assertEqual(status, 200, body)
        self.assertFalse(body["ai"])
        self.assertEqual([i["status"] for i in body["items"]], ["active", "awaiting_confirmation"])
        self.assertEqual(body["calls_per_hour"]["total"], 6)
        state = pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", symbols=["AAPL", "MSFT"], book="live",
                                                                selection="auto", horizon="scalp"))
        run_id = state["run"]["id"]
        status, body = asgi("GET", f"/api/paper/automation/{run_id}/selection")
        self.assertEqual(status, 200, body)
        self.assertEqual([i["symbol"] for i in body["items"]], ["AAPL", "MSFT"])
        status, body = asgi("POST", f"/api/paper/automation/{run_id}/selection/recheck", {"symbol": "MSFT"})
        self.assertEqual(status, 202, body)
        self.assertIn((run_id, "MSFT"), sel.SUPERVISOR.requested)
        sel.SUPERVISOR.requested.clear()
        _, listing = asgi("GET", f"/api/paper/automation/{run_id}/selection")
        msft = next(item for item in listing["items"] if item["symbol"] == "MSFT")
        self.assertRegex(msft["proposal_key"], r"^[0-9a-f]{32}$")
        seen = {"symbol": "MSFT", "strategy": "rsi", "proposal_key": msft["proposal_key"]}
        url = f"/api/paper/automation/{run_id}/selection/confirm"
        status, body = asgi("POST", url, {**seen, "strategy": "macd"})
        self.assertEqual(status, 409, body)
        # Prompt 97: the confirmation names the proposal the owner reviewed; any other one is refused.
        status, body = asgi("POST", url, {"symbol": "MSFT", "strategy": "rsi"})
        self.assertEqual(status, 422, body)
        status, body = asgi("POST", url, {**seen, "proposal_key": "0" * 32})
        self.assertEqual(status, 409, body)
        self.assertIn("changed since you reviewed it", body["detail"])
        status, body = asgi("POST", url, seen)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["source"], "owner")
        status, body = asgi("POST", url, seen)
        self.assertEqual(status, 409, body)
        legacy = pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book="live", mode="sma"))
        status, _ = asgi("GET", f"/api/paper/automation/{legacy['run']['id']}/selection")
        self.assertEqual(status, 409)

    def test_options_endpoint_stays_compatible(self):
        status, body = asgi("GET", "/api/automation/options")
        self.assertEqual(status, 200)
        names = [s["name"] for s in body["strategies"]]
        self.assertIn("ai", names)
        self.assertEqual(body["selection"]["default"], "auto")
        self.assertNotIn("OpenAI + SMA", json.dumps(body))


class PortfolioDeleteTests(SelectionCase):
    def test_deleting_a_portfolio_removes_its_selection_rows(self):
        from backend import workspace
        workspace.initialize_workspace(self.db)
        book = workspace.create_portfolio(self.db, workspace.DEFAULT_PROFILE_ID,
                                          workspace.PortfolioCreate(name="Temporary"))["id"]
        seed_cards(self.db, [card("ema_cross")])
        run_id = pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book=book, selection="auto",
                                                                 horizon="scalp"))["run"]["id"]
        pa.stop_automation(self.db, run_id)
        workspace.delete_portfolio(self.db, workspace.DEFAULT_PROFILE_ID, book)
        with closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM strategy_selections WHERE run = ?",
                                                (run_id,)).fetchone(), (0,))
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])


class MigrationTests(unittest.TestCase):
    def test_v9_database_gains_selection_storage(self):
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            path = Path(folder) / "v9.sqlite3"
            with patch.object(database, "SCHEMA_VERSION", 9):
                database.migrate_database(path)
            database.migrate_database(path)
            database.migrate_database(path)
            with closing(sqlite3.connect(path)) as c:
                self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], database.SCHEMA_VERSION)
                self.assertTrue(c.execute("SELECT 1 FROM sqlite_master WHERE name='strategy_selections'").fetchone())
                settings = {r[1] for r in c.execute("PRAGMA table_info(automation_run_settings)")}
                positions = {r[1] for r in c.execute("PRAGMA table_info(automation_positions)")}
                self.assertTrue({"selection", "ai_review"} <= settings)
                self.assertTrue({"entry_strategy", "entry_params"} <= positions)
                self.assertEqual(c.execute("PRAGMA journal_mode").fetchone()[0], "wal")


if __name__ == "__main__":
    unittest.main()
