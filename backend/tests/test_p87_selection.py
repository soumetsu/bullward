"""Prompt 87 A: full-bar gate for automatic selection, capital-time horizon ranking, bounded AI retries and the
AI-versus-deterministic record. Temporary databases and fake routers only."""
from datetime import timedelta
import json
import unittest
from unittest.mock import patch

from backend import exits, paper_automation as pa, recommend, strategy_selection as sel, sweep
from backend.tests.test_recommend import sweep_result
from backend.tests.test_strategy_selection import FakeResult, FakeRouter, SelectionCase, card, check, run, seed_cards
from backend.tests.test_wave2_automation import CLOCK

HORIZON = {"scalp": "1m", "intraday": "15m", "swing": "1d"}


def seed(db, cards, weak=()):
    """Save ``cards``; the ones whose strategy is in ``weak`` pass the base bar but not the search hurdle."""
    result = sweep_result(cards)
    for built, detail in zip(cards, result["details"].values()):
        if built["strategy"] in weak:
            detail["multiple_testing"]["t_stat"] = 1.0
    recommend.save_sweep(db, result)


def exposed(built, time_in_market_pct, sessions):
    built["benchmark"] = {"time_in_market_pct": time_in_market_pct, "oos_sessions": sessions,
                          "starting_equity": 10_000.0}
    return built


class FullBarGateTests(SelectionCase):
    def test_passing_the_base_bar_only_never_activates_and_is_proposed(self):
        seed(self.db, [card("ema_cross"), card("rsi", passed=False)], weak=("ema_cross",))
        for router in (FakeRouter(raise_import=True),
                       FakeRouter(check=check({"ema": 0.9, "rsi": 0.9}), pick={"strategies": [{"strategy": "ema"}]})):
            result = self.select(router)
            self.assertEqual((result["status"], result["active"]), ("awaiting_confirmation", []))
            self.assertEqual(result["proposal"][0]["strategy"], "ema")          # ahead of the failing card
            self.assertEqual(result["proposal"][0]["evidence"], recommend.WEAK)
            self.assertIn("base bar", result["rationale"])
            self.assertNotIn("strategy_pick", [task for task, _ in router.calls])
        by = {c["strategy"]: c for c in result["candidates"]}
        self.assertTrue(by["ema"]["passed"])                                   # still visible as passing
        self.assertFalse(by["ema"]["eligible"])

    def test_only_eligible_cards_reach_the_active_set_and_the_ai_shortlist(self):
        seed(self.db, [card("ema_cross"), card("macd")], weak=("ema_cross",))
        router = FakeRouter(check=check({"ema": 0.9, "macd": 0.8}),
                            pick={"strategies": [{"strategy": "ema"}, {"strategy": "macd"}]})
        result = self.select(router)
        self.assertEqual([m["strategy"] for m in result["active"]], ["macd"])
        self.assertEqual([s["strategy"] for s in router.calls[1][1]["shortlist"]], ["macd"])

    def test_owner_can_still_confirm_and_start_a_base_bar_only_strategy(self):
        seed(self.db, [card("ema_cross")], weak=("ema_cross",))
        state = pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book="live", selection="auto",
                                                                horizon="scalp", confirmed={"AAPL": "ema"}))
        selection = state["symbols"][0]["selection"]
        self.assertEqual((selection["status"], selection["source"]), ("active", "owner"))
        with self.assertRaisesRegex(ValueError, "base bar only"):
            recommend.require_acknowledgement(self.db, "AAPL", "scalp", "ema", "1m", False)
        recommend.require_acknowledgement(self.db, "AAPL", "scalp", "ema", "1m", True)

    def test_a_scheduled_check_drops_an_incumbent_that_lost_its_evidence(self):
        seed(self.db, [card("ema_cross")])
        state = pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book="live", selection="auto",
                                                                horizon="scalp"))
        run_id = state["run"]["id"]
        before = sel.current(self.db, run_id, "AAPL")
        self.assertEqual(before["status"], "active")
        seed(self.db, [card("ema_cross")], weak=("ema_cross",))
        result = run(sel.select(self.db, symbol="AAPL", horizon="scalp", interval="1m", use_ai=False, current=before,
                                now=CLOCK))
        result["cycle_trigger"] = "schedule"
        from backend import standing
        scheduled = {"id": run_id, "resumed_at": None, "standing_session": standing._day(CLOCK)}
        with patch.object(sel, "_now", lambda now=None: CLOCK), patch.object(sel, "_same_session", lambda *a: True), \
                patch.object(standing, "_session_window", lambda *a: True):
            stored = sel.record(self.db, run_id, result, trigger="schedule", scheduled=scheduled)
        self.assertEqual((stored["status"], stored["active"]), ("awaiting_confirmation", []))

    def test_selections_made_under_the_old_rule_need_a_fresh_check(self):
        seed(self.db, [card("ema_cross")])
        with pa._reader(self.db) as c:
            revision = json.loads(sel.evidence_revision(c, "AAPL", "scalp"))
        self.assertEqual(revision[2], sel.EVIDENCE_RULES)
        self.assertEqual(len(revision), 5)              # the stored v13 form had two parts, so it never matches

    def test_new_simulation_rules_need_a_fresh_check_too(self):
        seed(self.db, [card("ema_cross")])
        before = sel._evidence_revision(self.db, "AAPL", "scalp")
        with patch.object(sweep, "ENGINE_RULES", sweep.ENGINE_RULES + 1):
            self.assertNotEqual(sel._evidence_revision(self.db, "AAPL", "scalp"), before)

    def test_only_a_card_tested_under_the_current_rules_is_activated(self):
        """AS3-1: a fresh selection must not reuse a complete, passing card from an older engine."""
        for rules, active in ((sweep.ENGINE_RULES, ["ema"]), (sweep.ENGINE_RULES - 1, [])):
            with self.subTest(engine_rules=rules):
                seed(self.db, [dict(card("ema_cross"), engine_rules=rules)])
                result = run(sel.select(self.db, symbol="AAPL", horizon="scalp", interval="1m", use_ai=False))
                self.assertEqual([member["strategy"] for member in result["active"]], active)

    def test_members_carry_the_validated_entry_rule_and_exit_profile(self):
        built = card("ema_cross")
        built["exit_profile"] = exits.ExitProfile(horizon="scalp", stop_atr=2.5, max_hold_bars=30).to_dict()
        seed(self.db, [built])
        member, = self.select(FakeRouter(raise_import=True))["active"]
        self.assertEqual((member["entry_rule"], member["exit_profile"]), ("state", built["exit_profile"]))
        untested, = sel._proposal(sel.build_candidates(self.db, "MSFT", "scalp", "1m"))
        self.assertEqual((untested["entry_rule"], untested["exit_profile"]), ("edge", None))

    def test_a_5m_card_is_a_research_lead_for_a_1m_run(self):
        built = card("ema_cross", interval="5m")
        built["exit_profile"] = exits.ExitProfile(horizon="scalp", stop_atr=2.5, max_hold_bars=30).to_dict()
        seed(self.db, [built])
        selected = self.select(FakeRouter(raise_import=True), interval="1m")
        self.assertEqual((selected["status"], selected["active"]), ("awaiting_confirmation", []))
        candidate = next(row for row in selected["candidates"] if row["strategy"] == "ema")
        self.assertFalse(candidate["eligible"])
        self.assertIn("Tested on 5m", candidate["interval_warning"])
        member, = selected["proposal"]
        self.assertEqual((member["entry_rule"], member["exit_profile"]), ("edge", None))
        self.assertEqual((member["policy"]["interval"], member["policy"]["instrument"]), ("5m", "stock"))

    def test_the_policy_names_the_rolling_rule_and_its_published_variant(self):
        built = card("ema_cross")
        built["evidence_scope"] = {"scope": "rolling_rule", "instrument": "stock", "interval": "1m", "folds": 5,
                                   "variants": 3, "published_variant": {"folds": 1, "trades": 4, "net_pnl": -12.5}}
        seed(self.db, [built])
        member, = self.select(FakeRouter(raise_import=True))["active"]
        self.assertEqual(member["policy"]["scope"], "rolling_rule")
        self.assertEqual(member["policy"]["published_variant"]["net_pnl"], -12.5)
        self.assertTrue(member["evidence_warnings"])


class CapitalTimeTests(SelectionCase):
    def test_horizons_rank_by_return_per_session_held_not_dollars_per_trade(self):
        # Swing earns more per trade; scalp earns more per session its capital is in use.
        swing = exposed(card("ema_cross", horizon="swing", interval="1d"), 60.0, 2520)
        scalp = exposed(card("ema_cross"), 20.0, 60)
        swing["metrics"]["net_pnl"], scalp["metrics"]["net_pnl"] = 3_000.0, 600.0
        seed(self.db, [swing])
        seed(self.db, [scalp])
        horizon, interval, summary = sel.resolve_multi_horizon(self.db, "AAPL")
        self.assertEqual((horizon, interval), ("scalp", "1m"))
        # $390 after tax over 12 held sessions against $1,950 over 1,512 held sessions, on $10,000.
        self.assertAlmostEqual(summary["scalp"]["return_per_session_pct"], 390 / 10_000 / 12 * 100, places=4)
        self.assertAlmostEqual(summary["swing"]["return_per_session_pct"], 1950 / 10_000 / 1512 * 100, places=4)
        self.assertGreater(summary["swing"]["best_expectancy"], summary["scalp"]["best_expectancy"])

    def test_an_eligible_horizon_beats_a_better_looking_weak_one(self):
        seed(self.db, [exposed(card("ema_cross"), 5.0, 60)], weak=("ema_cross",))
        seed(self.db, [exposed(card("macd", horizon="swing", interval="1d"), 60.0, 2520)])
        horizon, _, summary = sel.resolve_multi_horizon(self.db, "AAPL")
        self.assertEqual(horizon, "swing")
        self.assertEqual((summary["scalp"]["passing"], summary["scalp"]["eligible"]), (1, 0))

    def test_every_eligible_card_competes_not_only_each_horizons_best_per_trade(self):
        # The best scalp card per trade earns little per session held; the other scalp card earns the most of all.
        per_trade = exposed(card("ema_cross"), 100.0, 60)
        per_session = exposed(card("macd", interval="5m"), 2.0, 60)
        swing = exposed(card("ema_cross", horizon="swing", interval="1d"), 60.0, 100)
        per_trade["metrics"].update(net_pnl=900.0)
        per_session["metrics"].update(net_pnl=600.0)
        swing["metrics"].update(net_pnl=900.0)
        seed(self.db, [per_trade, per_session])
        seed(self.db, [swing])
        horizon, interval, summary = sel.resolve_multi_horizon(self.db, "AAPL")
        self.assertEqual((horizon, interval), ("scalp", "5m"))
        self.assertEqual((summary["scalp"]["best_strategy"], summary["scalp"]["best_interval"]), ("macd", "5m"))

    def test_owner_confirmed_horizon_is_kept_while_nothing_is_eligible(self):
        seed(self.db, [card("rsi", passed=False, horizon="intraday", interval="15m")])
        seed(self.db, [card("ema_cross")], weak=("ema_cross",))
        current = {"status": "active", "source": "owner", "horizon": "intraday", "interval": "15m",
                   "active": [{"strategy": "rsi", "label": "RSI", "params": {"period": 14, "bullish": 55, "bearish": 45},
                               "confirmed": True}]}
        result = self.select(FakeRouter(raise_import=True), horizon="auto", current=current)
        self.assertEqual((result["horizon"], result["interval"], result["source"]), ("intraday", "15m", "owner"))
        self.assertTrue(result["active"][0]["confirmed"])


class PickComparisonTests(SelectionCase):
    def test_each_selection_records_the_deterministic_and_the_ai_pick(self):
        seed_cards(self.db, [card("ema_cross"), card("macd")])
        router = FakeRouter(check=check({"ema": 0.9, "macd": 0.8}), pick={"strategies": [{"strategy": "macd"}]})
        result = self.select(router)
        comparison = result["features"]["pick_comparison"]
        self.assertEqual((comparison["ai"], comparison["same"], comparison["used"]), (["macd"], False, "ai"))
        self.assertEqual(comparison["ai_from"], "pick")
        self.assertEqual(set(comparison["deterministic"]), {"ema", "macd"})
        self.assertEqual(sel.public(result)["pick_comparison"], comparison)
        failed = self.select(FakeRouter(check=check({"ema": 0.9, "macd": 0.8}), pick=None))
        self.assertEqual((failed["features"]["pick_comparison"]["ai"], failed["features"]["pick_comparison"]["used"]),
                         (None, "deterministic"))


    def test_a_kept_set_repeats_the_real_answer_and_says_so(self):
        seed_cards(self.db, [card("ema_cross"), card("macd")])
        fits = check({"ema": 0.9, "macd": 0.8})
        first = self.select(FakeRouter(check=fits, pick={"strategies": [{"strategy": "macd"}]}))
        kept = self.select(FakeRouter(check=fits), current=first)
        comparison = kept["features"]["pick_comparison"]
        self.assertEqual((comparison["ai"], comparison["ai_from"]), (["macd"], "reused"))
        # The switch policy can keep an older set than the one the AI named; the record stays the AI's own answer.
        held = dict(first, active=[sel._member(c) for c in sel.build_candidates(self.db, "AAPL", "scalp", "1m")
                                   if c["strategy"] == "ema"])
        comparison = self.select(FakeRouter(check=fits), current=held)["features"]["pick_comparison"]
        self.assertEqual((comparison["ai"], comparison["ai_from"]), (["macd"], "reused"))

    def test_a_failed_pick_is_never_kept_as_an_ai_answer_and_is_picked_again(self):
        seed_cards(self.db, [card("ema_cross"), card("macd")])
        fits = check({"ema": 0.9, "macd": 0.8})
        for standing_cycle in (False, True):
            failed = self.select(FakeRouter(check=fits), standing_cycle=standing_cycle)
            self.assertIsNone(failed["last_pick_at"])
            self.assertEqual((failed["features"]["pick_comparison"]["ai"],
                              failed["features"]["pick_comparison"]["ai_from"]), (None, None))
            # Same shortlist and unchanged context, even when the switch policy restored an AI-sourced set.
            router = FakeRouter(check=fits, pick={"strategies": [{"strategy": "macd"}]})
            again = self.select(router, current=dict(failed, source="ai"), standing_cycle=standing_cycle,
                                skip_if_unchanged=True)
            self.assertEqual([task for task, _ in router.calls], ["strategy_check", "strategy_pick"])
            self.assertEqual(again["features"]["pick_comparison"]["ai"], ["macd"])
            self.assertIsNotNone(again["last_pick_at"])

    def test_the_stored_record_names_the_set_after_the_switch_policy(self):
        seed_cards(self.db, [card("ema_cross"), card("macd")])
        run_id = pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book="live", selection="auto",
                                                                 horizon="scalp"))["run"]["id"]
        result = self.select(FakeRouter(check=check({"ema": 0.9, "macd": 0.8}), pick={"strategies": [{"strategy": "macd"}]}))
        result["cycle_trigger"] = "schedule"
        from backend import standing
        scheduled = {"id": run_id, "resumed_at": None, "standing_session": standing._day(CLOCK)}
        kept = [m for m in sel.current(self.db, run_id, "AAPL")["active"] if m["strategy"] == "ema"]
        with patch.object(sel, "_now", lambda now=None: CLOCK), patch.object(sel, "_same_session", lambda *a: True), \
                patch.object(standing, "_session_window", lambda *a: True), \
                patch.object(standing, "switch_policy", lambda c, r, p, res, n, t: dict(res, active=kept)):
            stored = sel.record(self.db, run_id, result, trigger="schedule", scheduled=scheduled)
        comparison = stored["features"]["pick_comparison"]
        self.assertEqual((comparison["ai"], comparison["final"]), (["macd"], ["ema"]))


class RetryTests(SelectionCase):
    """H13: a failed AI check is retried soon, a bounded number of times, never past the spend cap."""

    def failing(self, error, attempts, stage="strategy_check"):
        """Drive the supervisor. Calls of ``stage`` fail: with ``error``, or for "once" only the first time."""
        seed_cards(self.db, [card("ema_cross")])
        run_id = pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book="live", selection="auto",
                                                                 horizon="scalp"))["run"]["id"]
        calls, waits = [], []

        async def ask(task, **kwargs):
            calls.append(task)
            if task != stage or error == "once" and calls.count(stage) > 1:
                raw = (check({"ema": 0.9}) if task == "strategy_check" else {"strategies": [{"strategy": "ema"}]})
                return FakeResult(kwargs["schema"].model_validate(raw), provider="test", model="test-model")
            if error in ("down", "once"):
                raise RuntimeError(error)
            return FakeResult(None, provider="none", model=None, error=error)
        supervisor = sel.SelectionSupervisor(ask=ask)
        spec = {"id": run_id, "symbols": ["AAPL"], "selection": "auto", "interval": "1m", "horizon": "scalp",
                "resumed_at": None}
        clock = [CLOCK]

        async def cycle(moment):
            clock[0] = moment
            due = supervisor.due(self.db, [spec], moment)
            supervisor.schedule(self.db, due, moment)
            for task in list(supervisor.tasks):
                await task
            return bool(due)

        async def drive():
            moment = CLOCK
            with patch.object(sel, "_now", lambda value=None: value or clock[0]):
                await cycle(moment)
                for _ in range(attempts):
                    for minute in range(1, 31):
                        if await cycle(moment + timedelta(minutes=minute)):
                            moment += timedelta(minutes=minute)
                            waits.append(minute)
                            break
        run(drive())
        return calls, waits, sel.current(self.db, run_id, "AAPL")

    def test_backoff_is_bounded_then_the_normal_cadence_returns(self):
        calls, waits, state = self.failing("down", 5)
        self.assertEqual(waits, [2, 5, 10, 30, 2])
        self.assertEqual(state["source"], "deterministic")          # the fallback stays usable meanwhile
        self.assertEqual(state["active"][0]["strategy"], "ema")

    def test_a_failed_final_pick_is_retried_until_one_succeeds(self):
        calls, waits, state = self.failing("once", 1, stage="strategy_pick")
        self.assertEqual((waits, calls), ([2], ["strategy_check", "strategy_pick"] * 2))
        self.assertEqual((state["source"], state["features"]["pick_comparison"]["ai_from"]), ("ai", "pick"))

    def test_a_pick_stopped_by_the_spend_cap_waits_for_the_normal_cadence(self):
        _, waits, state = self.failing("daily_cap", 2, stage="strategy_pick")
        self.assertEqual((waits, state["source"]), ([30, 30], "deterministic"))

    def test_a_reached_spend_cap_waits_for_the_normal_cadence(self):
        _, waits, state = self.failing("daily_cap", 2)
        self.assertEqual(waits, [30, 30])
        self.assertEqual(state["source"], "deterministic")


if __name__ == "__main__":
    unittest.main()
