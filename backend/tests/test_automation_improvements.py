"""Milestone 2 verification: risk profiles, correlated/experimental indicators, AI deduplication & expiry,
bounded AI profit-target adjustments, and fill/partial/rejection/ambiguous-broker/restart exit safety.
Isolated temp DBs and mocked AI/broker calls only."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import unittest
from unittest.mock import patch

from backend import (
    ai_router,
    backtest,
    exits,
    indicators,
    option_strategy,
    paper,
    paper_automation as pa,
    risk,
    scanner,
    signal_params,
    strategy_selection as sel,
    sweep,
    target_advisor,
    venues,
)
from backend.paper import process_live_account, transaction
from backend.tests.test_recommend import make_card, sweep_result
from backend.tests.test_strategy_selection import FakeResult, FakeRouter, card, check, seed_cards
from backend.tests.test_wave2_automation import CLOCK, Case, trade


class RiskPolicyAndAutoDecisionTests(Case):
    def test_risk_profiles_define_entry_sizing_and_exit_management_within_hard_limits(self):
        cons = risk.risk_profile("conservative")
        bal = risk.risk_profile("balanced")
        agg = risk.risk_profile("aggressive")
        self.assertLess(cons.risk_pct, bal.risk_pct)
        self.assertLess(bal.risk_pct, agg.risk_pct)
        self.assertLess(cons.max_position_pct_cap, bal.max_position_pct_cap)
        self.assertLess(cons.max_positions_cap, bal.max_positions_cap)
        self.assertLess(cons.breakeven_r_scale, bal.breakeven_r_scale)
        self.assertEqual(bal.breakeven_r_scale, agg.breakeven_r_scale)

        base = exits.default_profile("intraday")
        c_prof = exits.risk_adjusted_profile(base, "conservative")
        b_prof = exits.risk_adjusted_profile(base, "balanced")
        a_prof = exits.risk_adjusted_profile(base, "aggressive")
        # Hard stops, mandatory session flatten, and aggressive exit protection are NEVER loosened.
        self.assertEqual(c_prof.stop_atr, base.stop_atr)
        self.assertEqual(b_prof, base)
        self.assertEqual(a_prof, base)
        # Conservative protects profits earlier within hard limits.
        self.assertLess(c_prof.breakeven_after_r, b_prof.breakeven_after_r)
        self.assertLess(c_prof.trail_atr, b_prof.trail_atr)

    def test_auto_decision_enforces_risk_level_opposition_regime_and_group_rules(self):
        # Balanced blocks when an active peer in another style group holds opposing state (-1).
        blocked_bal = pa.auto_decision(
            {"ema": "up", "macd": None}, ["ema", "macd"],
            states={"ema": 1, "macd": -1}, regimes={"ema": "trend", "macd": "trend"},
            risk_level="balanced",
        )
        self.assertIsNone(blocked_bal["direction"])
        self.assertEqual(blocked_bal["skip_category"], "opposing_active_state")
        self.assertEqual(blocked_bal["opposing"], ["macd"])

        # Aggressive risks more per entry but checks opposition like the other levels.
        blocked_agg = pa.auto_decision(
            {"ema": "up", "macd": None}, ["ema", "macd"],
            states={"ema": 1, "macd": -1}, regimes={"ema": "trend", "macd": "trend"},
            risk_level="aggressive",
        )
        self.assertEqual((blocked_agg["direction"], blocked_agg["opposing"]), (None, ["macd"]))

        # Conservative blocks secondary-only trigger when multiple distinct groups are active.
        blocked_secondary = pa.auto_decision(
            {"ema": None, "macd": "up"}, ["ema", "macd"],
            states={"ema": 0, "macd": 1}, regimes={"ema": "trend", "macd": "trend"},
            risk_level="conservative",
        )
        self.assertIsNone(blocked_secondary["direction"])
        self.assertEqual(blocked_secondary["skip_category"], "insufficient_confirmation")

        # Correlated EMA + SMA count as 1 style group, while EMA + ADX count as 2 independent groups.
        corr = pa.auto_decision(
            {"ema": "up", "sma": "up"}, ["ema", "sma"],
            states={"ema": 1, "sma": 1}, regimes={"ema": "trend", "sma": "trend"},
            risk_level="balanced",
        )
        self.assertEqual(corr["groups_fired"], ["trend_ma"])
        ortho = pa.auto_decision(
            {"ema": "up", "adx": "up"}, ["ema", "adx"],
            states={"ema": 1, "adx": 1},
            regimes={"ema": "trend", "adx": "trend"},
            risk_level="conservative",
        )
        self.assertEqual(ortho["direction"], "up")
        self.assertEqual(ortho["groups_fired"], ["trend_ma", "trend_directional"])


class IndicatorAndSelectionDiversityTests(Case):
    def test_experimental_signals_excluded_from_defaults_and_auto_recommendations(self):
        defaults = set(indicators.list_signals())
        all_signals = set(indicators.list_signals(include_experimental=True))
        for exp in ("donchian_breakout", "keltner_breakout", "volume_trend", "bb_reversion"):
            self.assertNotIn(exp, defaults)
            self.assertIn(exp, all_signals)
            self.assertTrue(indicators.is_experimental(exp))
            self.assertNotIn(exp, sel.candidate_names())
            for fams in sweep.HORIZON_FAMILIES.values():
                self.assertNotIn(exp, fams)
            with self.assertRaises(ValueError):
                indicators.evaluate_signal(exp, [])
        # Experimental signals still run deterministically when opted in explicitly for research.
        bars = [{"timestamp": (CLOCK + timedelta(minutes=i)).isoformat(), "open": 100 + i * 0.2,
                 "high": 100.5 + i * 0.2, "low": 99.5 + i * 0.2, "close": 100.2 + i * 0.2,
                 "volume": 1000 + i * 20, "ended": True} for i in range(60)]
        for exp in ("donchian_breakout", "keltner_breakout", "volume_trend", "bb_reversion"):
            out = indicators.evaluate_signal(exp, bars, allow_experimental=True)
            self.assertEqual(len(out), len(bars))

    def test_orb_adapts_opening_bars_by_interval_for_15m_and_1h(self):
        # ORB adapts bar counts for 15m and 1h sessions so 1h sessions never ask for 15 hourly bars.
        self.assertEqual(sweep.family_variants("orb", "1h"), ({"orb": {"opening_bars": 1}}, {"orb": {"opening_bars": 2}}))
        self.assertEqual(sweep.family_variants("orb", "15m"), ({"orb": {"opening_bars": 2}}, {"orb": {"opening_bars": 4}}))
        self.assertEqual(sweep.family_variants("orb", "5m"), ({"orb": {"opening_bars": 3}}, {"orb": {"opening_bars": 6}}))
        self.assertEqual(sweep.family_variants("orb", "1m"), ({}, {"orb": {"opening_bars": 30}}))

    def test_diversified_deterministic_selection_avoids_correlated_ema_sma_duplicate(self):
        cards = [
            make_card(symbol="AAPL", horizon="swing", interval="1d", strategy="ema_cross", win=40, loss=-10),
            make_card(symbol="AAPL", horizon="swing", interval="1d", strategy="sma_cross", win=38, loss=-10),
            make_card(symbol="AAPL", horizon="swing", interval="1d", strategy="macd", win=35, loss=-10),
            make_card(symbol="AAPL", horizon="swing", interval="1d", strategy="adx", win=32, loss=-10),
        ]
        for c in cards:
            c["params"] = {}
        seed_cards(self.db, cards)
        candidates = sel.build_candidates(self.db, "AAPL", "swing", "1d")
        picked = sel.deterministic(candidates, symbol="AAPL", horizon="swing", interval="1d", reason="test")
        names = [m["strategy"] for m in picked["active"]]
        self.assertEqual(len(names), 3)
        # ema, macd and adx come from 3 distinct style groups (sma is not duplicated alongside ema).
        self.assertIn("ema", names)
        self.assertIn("macd", names)
        self.assertIn("adx", names)
        self.assertNotIn("sma", names)


class AIDeduplicationAndExpiryTests(Case):
    def setUp(self):
        super().setUp()
        sel._ACTIVE.clear()
        sel._PREVIEW.clear()
        scanner.clear_cache()

    def test_selection_skips_duplicate_ai_calls_on_unchanged_context_and_respects_expiry(self):
        seed_cards(self.db, [card("ema_cross"), card("macd")])
        first_router = FakeRouter(check=check({"ema": 0.9, "macd": 0.7}),
                                  pick={"strategies": [{"strategy": "ema"}], "rationale": "EMA leads."})
        first = asyncio.run(sel.select(self.db, symbol="AAPL", horizon="scalp", interval="1m",
                                       ask=first_router, now=CLOCK))
        self.assertEqual(len(first_router.calls), 2)

        # Unchanged context 20 minutes later with skip_if_unchanged=True: zero AI calls!
        second_router = FakeRouter(check=check({"ema": 0.9, "macd": 0.7}),
                                   pick={"strategies": [{"strategy": "ema"}]})
        deduped = asyncio.run(sel.select(self.db, symbol="AAPL", horizon="scalp", interval="1m",
                                         current=first, ask=second_router,
                                         now=CLOCK + timedelta(minutes=20), skip_if_unchanged=True))
        self.assertEqual(second_router.calls, [])
        self.assertTrue(deduped.get("deduplicated"))
        self.assertEqual(deduped["est_cost_usd"], 0.0)

        # Past horizon expiry (scalp = 90m): is_expired is True and select refreshes via AI.
        stale_now = CLOCK + timedelta(minutes=95)
        self.assertTrue(sel.is_expired(first, stale_now))
        third_router = FakeRouter(check=check({"ema": 0.9, "macd": 0.7}),
                                  pick={"strategies": [{"strategy": "ema"}]})
        refreshed = asyncio.run(sel.select(self.db, symbol="AAPL", horizon="scalp", interval="1m",
                                           current=first, ask=third_router, now=stale_now, skip_if_unchanged=True))
        self.assertFalse(refreshed.get("deduplicated", False))
        self.assertGreaterEqual(len(third_router.calls), 1)

    def test_scanner_screen_deduplicates_identical_frozen_candle(self):
        calls = []

        async def fake_model(payload):
            calls.append(payload)
            return scanner.Screen(regime="trend", catalyst="clear", proceed=True, note="Clean trend.")

        snap = {
            "id": "s1", "missing": [],
            "facts": {
                "symbol": "AAPL", "interval": "5m", "candle_timestamp": "2026-12-15T15:55:00Z",
                "decision_time": "2026-12-15T16:00:00Z", "close": 100.0,
                "sma": {"short": 100.2, "long": 99.8, "crossover": "up"},
                "account": {"shares": 0},
            },
        }
        r1 = asyncio.run(scanner.screen(snap, news_mode="off", run_model=fake_model, use_cache=True))
        r2 = asyncio.run(scanner.screen(snap, news_mode="off", run_model=fake_model, use_cache=True))
        self.assertEqual(r1, r2)
        self.assertEqual(len(calls), 1)

    def test_profit_target_task_locked_to_openai_with_deterministic_fallback(self):
        spec = ai_router.TASKS["profit_target"]
        self.assertEqual((spec.provider, spec.fallback), (ai_router.OPENAI, ai_router.NONE))
        with self.assertRaises(ValueError):
            ai_router.update_settings(task="profit_target", provider=ai_router.DEEPSEEK)


class BoundedTargetAdjustmentAndPositionSafetyTests(Case):
    def test_bounded_target_adjustment_enforces_step_cumulative_frequency_cooldown_and_anti_goalpost(self):
        policy = exits.TargetAdjustmentPolicy(
            max_step_atr=0.5, max_cumulative_away_atr=0.75, max_cumulative_closer_atr=1.0,
            max_adjustments=2, max_outward_adjustments=1, min_cooldown_seconds=300,
            near_target_lock_fraction=0.80,
        )
        # 1. Oversized outward proposal (108 vs 104, ATR=2 -> max step = +1.0) is clamped to 105.0.
        r1 = exits.apply_target_adjustment(
            entry_price=100.0, current_target=104.0, proposed_target=108.0, current_price=101.0,
            atr=2.0, rationale="Strong trend continuation.", now=CLOCK, policy=policy,
        )
        self.assertTrue(r1["applied"])
        self.assertTrue(r1["clamped"])
        self.assertEqual((r1["old_target"], r1["new_target"]), (104.0, 105.0))
        self.assertEqual(r1["direction"], "extend")

        # 2. Cooldown blocks immediate second adjustment.
        r_cool = exits.apply_target_adjustment(
            entry_price=100.0, current_target=105.0, proposed_target=103.5, current_price=101.5,
            atr=2.0, rationale="Too soon.", now=CLOCK + timedelta(seconds=60), history=[r1], policy=policy,
        )
        self.assertFalse(r_cool["applied"])
        self.assertEqual(r_cool["code"], "cooldown_active")

        # 3. Second outward extension is rejected (anti-goalpost-moving max_outward_adjustments=1).
        r_out2 = exits.apply_target_adjustment(
            entry_price=100.0, current_target=105.0, proposed_target=106.0, current_price=101.5,
            atr=2.0, rationale="Push again.", now=CLOCK + timedelta(seconds=400), history=[r1], policy=policy,
        )
        self.assertFalse(r_out2["applied"])
        self.assertEqual(r_out2["code"], "outward_limit_reached")

        # 4. Near-achievable-gain lock blocks even a first outward extension when price >= 80% of target distance.
        r_near = exits.apply_target_adjustment(
            entry_price=100.0, current_target=104.0, proposed_target=105.0, current_price=103.3,
            atr=2.0, rationale="Keep moving away.", now=CLOCK, history=[], policy=policy,
        )
        self.assertFalse(r_near["applied"])
        self.assertEqual(r_near["code"], "near_achievable_gain")

        # 5. Tightening closer to current price is allowed after cooldown and bounded above current price.
        r2 = exits.apply_target_adjustment(
            entry_price=100.0, current_target=105.0, proposed_target=104.2, current_price=102.0,
            atr=2.0, rationale="Momentum fading near resistance.", now=CLOCK + timedelta(seconds=400),
            history=[r1], policy=policy,
        )
        self.assertTrue(r2["applied"])
        self.assertEqual(r2["new_target"], 104.2)
        self.assertEqual(r2["direction"], "tighten")

        # 6. Frequency cap blocks 3rd adjustment when max_adjustments=2.
        r3 = exits.apply_target_adjustment(
            entry_price=100.0, current_target=104.2, proposed_target=103.5, current_price=102.0,
            atr=2.0, rationale="Third tweak.", now=CLOCK + timedelta(seconds=900),
            history=[r1, r2], policy=policy,
        )
        self.assertFalse(r3["applied"])
        self.assertEqual(r3["code"], "max_adjustments_reached")

    def test_target_advisor_updates_db_audit_trail_without_touching_stop_or_cutoff(self):
        state = self.start(mode="sma", horizon="scalp", interval="5m")
        run_id = state["run"]["id"]
        prof = exits.default_profile("scalp")
        es = exits.open_state(prof, "long", 100.0, 5, 2.0)
        cutoff = CLOCK + timedelta(hours=2)
        plan = risk.build_exit_plan(100.0, stop_distance=es.initial_risk_per_unit, take_profit=es.target,
                                    time_cutoff=cutoff)
        exit_state = {"horizon": "scalp", "profile": prof.to_dict(), "state": es.to_dict(), "atr": 2.0,
                      "interval": "5m", "entry_candle": "2026-12-15T15:55:00Z", "cost_allowance": 0.02, "pending": None}
        with transaction(self.db) as c:
            pa._insert_position(c, pa._run(c, run_id), {"id": None, "symbol": "AAPL"}, code="AAPL",
                                instrument="stock", venue="local", quantity=5, entry_price=100.0, plan=plan,
                                sizing={}, gates={"ok": True, "reasons": []}, opened_at=CLOCK.isoformat(),
                                exit_state=exit_state)
            c.execute("UPDATE paper_accounts SET shares=5, cost_basis='500' WHERE id='live'")
        pos_id = self.rows("SELECT id FROM automation_positions WHERE run=?", run_id)[0]["id"]
        trade(self.db, "AAPL", 101.0, CLOCK)

        async def fake_ask(task, *, instructions, payload, schema, timeout=None):
            self.assertEqual(task, "profit_target")
            self.assertNotIn("book", payload)
            return FakeResult(schema(action="adjust", proposed_target=102.4,
                                     rationale="Fade into resistance before close."),
                              provider="openai", model="gpt-4.1-mini")

        outcome = asyncio.run(target_advisor.review_position(self.db, pos_id, ask=fake_ask, now=CLOCK))
        self.assertTrue(outcome["applied"])
        self.assertEqual(outcome["old_target"], 103.0)
        self.assertEqual(outcome["new_target"], 102.4)
        row = self.rows("SELECT * FROM automation_positions WHERE id=?", pos_id)[0]
        stored_plan = json.loads(row["exit_plan"])
        stored_state = json.loads(row["exit_state"])
        # Stop loss and mandatory time cutoff are strictly unchanged!
        self.assertEqual(stored_plan["stop_loss"], plan.stop_loss)
        self.assertEqual(stored_plan["time_cutoff"], plan.time_cutoff.isoformat())
        self.assertEqual(datetime.fromisoformat(stored_plan["time_cutoff"]), cutoff)
        self.assertEqual(stored_plan["take_profit"], 102.4)
        self.assertEqual(stored_state["state"]["target"], 102.4)
        self.assertEqual(stored_state["state"]["stop"], es.stop)
        # Public position exposes audit trail (old/new target + rationale).
        pub = pa.automation_state(self.db, run_id)["positions"][0]
        self.assertEqual(len(pub["target_adjustments"]), 1)
        self.assertEqual(pub["target_adjustments"][0]["rationale"], "Fade into resistance before close.")

    def test_ambiguous_broker_exit_partial_buy_and_restart_prevent_duplicate_exits(self):
        # Set up a Webull-venue position with partial entry fill, ambiguous exit response, and restart recovery.
        state = self.start(mode="sma")
        run_id = state["run"]["id"]
        plan = risk.build_exit_plan(100.0, stop_distance=2.0, take_profit=106.0)
        with transaction(self.db) as c:
            c.execute("INSERT INTO tickets VALUES ('entry-1','live','AAPL','BUY',10,'100','partially_filled',?,NULL)",
                      (CLOCK.isoformat(),))
            pa._insert_position(c, pa._run(c, run_id), {"id": None, "symbol": "AAPL"}, code="AAPL",
                                instrument="stock", venue="webull", quantity=10, entry_price=100.0, plan=plan,
                                sizing={"entry_price_pending": True}, gates={"ok": True, "reasons": []},
                                ref="entry-1", opened_at=None)
            # Partial BUY fill of 4 shares arrives at $100.50 -> position opens for 4 shares with rebased stop 98.50.
            pa.reconcile_entry_fill(c, {"ref": "entry-1", "side": "BUY", "filled_qty": 4, "price": "100.50",
                                        "status": "partially_filled"})
        row = self.rows("SELECT * FROM automation_positions WHERE run=?", run_id)[0]
        self.assertEqual((row["status"], row["quantity"]), ("open", 4))
        self.assertAlmostEqual(json.loads(row["exit_plan"])["stop_loss"], 98.5)

        # Trigger stop exit with an ambiguous broker failure (ticket moved to 'unconfirmed' before timeout).
        trade(self.db, "AAPL", 98.0, CLOCK + timedelta(seconds=10))
        submit_calls = []

        def ambiguous_submit(db, book, code, opt, side, qty, limit, ref, **kwargs):
            submit_calls.append((side, qty, ref))
            with transaction(db) as c:
                c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,NULL)",
                          (ref, book, code, side, qty, str(limit), "unconfirmed", CLOCK.isoformat()))
            raise TimeoutError("broker timeout after orders/place")

        events = pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=15), submit=ambiguous_submit)
        self.assertEqual(len(submit_calls), 1)
        self.assertEqual(events[0][2], "unconfirmed")
        row = self.rows("SELECT * FROM automation_positions WHERE run=?", run_id)[0]
        self.assertEqual(row["status"], "exiting")
        self.assertEqual(row["exit_ref"], submit_calls[0][2])

        # Backend restarts while exit ticket is still unconfirmed: fence MUST stay intact; no duplicate exit!
        pa.stop_previous_runs(self.db)
        events2 = pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=30), submit=ambiguous_submit)
        self.assertEqual(len(submit_calls), 1)  # ZERO duplicate exits!
        self.assertEqual(events2, [])

        # Broker finally reports the exit order was cancelled with partial fill of 2 of 4 shares.
        with transaction(self.db) as c:
            c.execute("UPDATE tickets SET status='cancelled' WHERE id=?", (row["exit_ref"],))
            c.execute("INSERT INTO sandbox_book VALUES ('live','fp',?)", (json.dumps({
                "broker_orders": [{"ref": row["exit_ref"], "side": "SELL", "filled_qty": 2,
                                   "price": "98.10", "status": "cancelled"}],
            }),))
        events3 = pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=45), submit=ambiguous_submit)
        self.assertIn((row["id"], "partial"), events3)
        # The stop still stands, so the remaining 2 shares are routed at once: exactly 2, under a new order ID.
        rem = self.rows("SELECT * FROM automation_positions WHERE id=?", row["id"])[0]
        self.assertEqual((rem["status"], rem["quantity"]), ("exiting", 2))
        self.assertEqual([call[:2] for call in submit_calls], [("SELL", 4), ("SELL", 2)])
        self.assertEqual(rem["exit_ref"], submit_calls[1][2])
        self.assertNotEqual(submit_calls[0][2], submit_calls[1][2])
        self.assertAlmostEqual(json.loads(rem["exit_plan"])["stop_loss"], 98.5)

    def test_zero_dte_mandatory_flatten_never_postponed_by_target_adjustment(self):
        # 0DTE option expiring on CLOCK's ET date (2026-12-15): mandatory 15:30 ET flatten stays immutable.
        code = "SPY261215C00600000"
        state = self.start(mode="sma")
        run_id = state["run"]["id"]
        plan = risk.build_exit_plan(2.0, stop_pct=0.25, take_profit_pct=0.30, trail_pct=0.15,
                                    expiry="2026-12-15", now=CLOCK)
        self.assertTrue(plan.zero_dte)
        with transaction(self.db) as c:
            pa._insert_position(c, pa._run(c, run_id), {"id": None, "symbol": "SPY"}, code=code,
                                instrument="option", venue="local", quantity=2, entry_price=2.0, plan=plan,
                                sizing={}, gates={"ok": True, "reasons": []}, opened_at=CLOCK.isoformat())
            c.execute("INSERT INTO contracts VALUES ('live', ?, 2, '400', '2.10', ?)", (code, CLOCK.isoformat()))
        pos_id = self.rows("SELECT id FROM automation_positions WHERE run=?", run_id)[0]["id"]
        out = target_advisor.apply_recommendation_to_position(
            self.db, pos_id, proposed_target=2.45, current_price=2.10,
            rationale="Take quicker profit on 0DTE.", now=CLOCK, provider="openai", model="gpt-4.1-mini",
        )
        self.assertTrue(out["applied"])
        # At 15:30 ET (20:30 UTC), mandatory 0DTE flatten MUST fire regardless of target adjustments!
        flatten_now = datetime(2026, 12, 15, 20, 30, 0, tzinfo=UTC)
        submitted = []

        def ok_submit(db, book, c_code, opt, side, qty, limit, ref, **kwargs):
            submitted.append((c_code, side, qty))
            with transaction(db) as c:
                c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,NULL)",
                          (ref, book, c_code, side, qty, str(limit), "filled", flatten_now.isoformat()))
                c.execute("DELETE FROM contracts WHERE book=? AND code=?", (book, c_code))
            return "filled", "sold"

        events = pa.monitor_exits(
            self.db, now=flatten_now,
            option_quotes=lambda codes: {
                code: {"bid": 2.15, "ask": 2.20, "last": 2.18,
                       "quote_time_ms": int(flatten_now.timestamp() * 1000)}
            },
            submit=ok_submit,
        )
        self.assertEqual(submitted, [(code, "SELL", 2)])
        self.assertEqual(events[0][1], "zero_dte_flatten")

    def test_target_clamp_never_turns_tighten_into_extension(self):
        # Codex High #2 repro: current_target=110, current_price=111, proposed_target=109 must be rejected,
        # never clamped upward to 111.01 and mislabeled as a tighten!
        out = exits.apply_target_adjustment(
            entry_price=100.0,
            current_target=110.0,
            proposed_target=109.0,
            current_price=111.0,
            atr=2.0,
            side="long",
            rationale="Tighten profit target.",
            now=CLOCK,
            horizon="intraday",
        )
        self.assertFalse(out["applied"])
        self.assertEqual(out["code"], "direction_reversed")
        self.assertEqual(out["new_target"], 110.0)

    def test_delayed_target_reply_rejected_when_position_reopened_or_price_moved_near_target(self):
        # Codex High #3 repro: close + reopen on same position_id during async model call must NOT mutate new target!
        state = self.start(mode="sma", horizon="scalp", interval="5m")
        run_id = state["run"]["id"]
        prof = exits.default_profile("scalp")
        es = exits.open_state(prof, "long", 100.0, 5, 2.0)
        plan = risk.build_exit_plan(100.0, stop_distance=es.initial_risk_per_unit, take_profit=es.target)
        exit_state = {"horizon": "scalp", "profile": prof.to_dict(), "state": es.to_dict(), "atr": 2.0,
                      "interval": "5m", "entry_candle": "2026-12-15T15:55:00Z", "cost_allowance": 0.02, "pending": None}
        with transaction(self.db) as c:
            pa._insert_position(c, pa._run(c, run_id), {"id": None, "symbol": "AAPL"}, code="AAPL",
                                instrument="stock", venue="local", quantity=5, entry_price=100.0, plan=plan,
                                sizing={}, gates={"ok": True, "reasons": []}, opened_at=CLOCK.isoformat(),
                                exit_state=exit_state)
        pos_id = self.rows("SELECT id FROM automation_positions WHERE run=?", run_id)[0]["id"]
        trade(self.db, "AAPL", 101.0, CLOCK)

        async def slow_ask_with_reopen(task, *, instructions, payload, schema, timeout=None):
            # Simulate concurrent close + late BUY reopening the same position ID with new entry/target!
            new_es = exits.open_state(prof, "long", 105.0, 3, 2.0)
            new_plan = risk.build_exit_plan(105.0, stop_distance=new_es.initial_risk_per_unit, take_profit=new_es.target)
            new_state = dict(exit_state, state=new_es.to_dict())
            with transaction(self.db) as c:
                c.execute(
                    """UPDATE automation_positions SET status='open', entry_price=?, quantity=?,
                       opened_at=?, exit_plan=?, exit_state=? WHERE id=?""",
                    (105.0, 3, (CLOCK + timedelta(seconds=30)).isoformat(),
                     json.dumps(new_plan.to_dict()), json.dumps(new_state), pos_id),
                )
            return FakeResult(schema(action="adjust", proposed_target=102.5,
                                     rationale="Old recommendation from prior exposure."),
                              provider="openai", model="gpt-4.1-mini")

        out = asyncio.run(target_advisor.review_position(self.db, pos_id, ask=slow_ask_with_reopen, now=CLOCK))
        self.assertFalse(out["applied"])
        self.assertEqual(out["code"], "stale_position_state")
        row = self.rows("SELECT exit_plan, exit_state FROM automation_positions WHERE id=?", pos_id)[0]
        self.assertEqual(json.loads(row["exit_plan"])["take_profit"], 108.0)

        # Also verify live price re-check during async call: price rallies into near-target lock zone while waiting!
        trade(self.db, "AAPL", 105.5, CLOCK + timedelta(seconds=35))

        async def slow_ask_with_rally(task, *, instructions, payload, schema, timeout=None):
            # Price moves to 107.6 (87% of 105->108 target) while model is thinking!
            trade(self.db, "AAPL", 107.6, CLOCK + timedelta(seconds=45))
            return FakeResult(schema(action="adjust", proposed_target=109.0,
                                     rationale="Extend target."),
                              provider="openai", model="gpt-4.1-mini")

        out2 = asyncio.run(target_advisor.review_position(
            self.db, pos_id, ask=slow_ask_with_rally, now=CLOCK + timedelta(seconds=50),
        ))
        self.assertFalse(out2["applied"])
        self.assertEqual(out2["code"], "near_achievable_gain")

    def test_conservative_15pct_cap_enforced_in_option_sizing_and_final_notional_guard(self):
        # Codex Medium #4: Conservative 15% cap must apply to _option_plan AND _position_size_refusal!
        with transaction(self.db) as c:
            risk.risk_level(c, "live", "conservative")
            c.execute("UPDATE paper_accounts SET cash='10000', shares=0, cost_basis='0' WHERE id='live'")
            # 17% notional option order ($1,700 on $10,000 equity) exceeds Conservative 15% cap!
            refusal_cons = pa._position_size_refusal(c, "live", price=17.0, qty=1, option=True)
            self.assertIsNotNone(refusal_cons)
            self.assertIn("15%", refusal_cons)
            # Same 17% order is permitted under Balanced (20% cap).
            risk.risk_level(c, "live", "balanced")
            refusal_bal = pa._position_size_refusal(c, "live", price=17.0, qty=1, option=True)
            self.assertIsNone(refusal_bal)

        captured = {}

        def fake_candidate(db_path, view, now, **kwargs):
            captured["max_position_pct"] = view["max_position_pct"]
            return {"action": "skip", "reason": "probe"}

        cfg = {"allow_0dte": False, "risk_overrides": {}, "max_position_pct": 0.20, "exit_profile": None}
        facts = {"symbol": "AAPL", "sma": {"short": 100.0, "long": 99.0}, "candle_timestamp": CLOCK.isoformat()}
        with patch.object(option_strategy, "candidate", fake_candidate):
            pa._option_plan(self.db, facts, cfg, "conservative", "up", now=CLOCK)
        self.assertAlmostEqual(captured["max_position_pct"], 0.15)

    def test_benchmark_simulator_evaluates_entry_bar_stop_and_no_same_bar_exit_cash_reuse(self):
        # Codex Medium #7: verify entries at bar open do NOT reuse slots/cash freed by same-bar intrabar exits,
        # AND newly opened positions ARE evaluated for intrabar stops on their entry bar!
        from scripts import benchmark_automation as bm
        from backend import costs

        bars = []
        t0 = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)
        for i in range(45):
            ts = t0 + timedelta(days=i)
            px = (100.0 - i * 0.25) if i < 28 else (93.0 + (i - 27) * 2.5)
            bars.append({
                "timestamp": ts.isoformat(), "ts_ms": int(ts.timestamp() * 1000),
                "open": px, "high": px + 1.0, "low": px - 1.0, "close": px,
                "volume": 1_000_000, "ended": True,
            })
        _, _, votes = backtest.signal_series("ema_cross", bars, {"ema_cross": {"short": 9, "long": 21}})
        cross_idx = next(i for i in range(1, len(votes)) if votes[i] == 1 and votes[i - 1] != 1)
        entry_bar = cross_idx + 1
        # Entry bar opens normally, crashes intrabar far below ATR stop, then rallies to a higher close!
        # If entry-bar stop evaluation were skipped, this trade would show a big profit instead of stopping out!
        bars[entry_bar]["low"] = bars[entry_bar]["open"] - 35.0
        bars[entry_bar]["close"] = bars[entry_bar]["open"] + 4.0
        for j in range(entry_bar + 1, len(bars)):
            bars[j]["open"] = bars[entry_bar]["close"] + 1.0
            bars[j]["high"] = bars[j]["open"] + 2.0
            bars[j]["low"] = bars[j]["open"] - 0.5
            bars[j]["close"] = bars[j]["open"] + 1.5

        out = bm._simulate_portfolio_process(
            {"SPY": bars}, horizon="swing", interval="1d",
            start_idx_by_sym={"SPY": cross_idx - 2}, selected_by_sym={"SPY": []},
            risk_level="balanced", proposed=False,
            cost_profiles={"SPY": costs.profile_for("SPY", "default")},
        )
        self.assertEqual(out["trades"], 1)
        self.assertLess(out["net_pnl"], 0.0)


if __name__ == "__main__":
    unittest.main()
