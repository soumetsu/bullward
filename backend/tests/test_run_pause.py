"""Prompt 79 E2: pause, the deterministic resume feasibility check, resume semantics and backend-downtime recovery.
Temporary databases and patched indicator outputs only; no network, no model calls and no broker calls."""
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
import os
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

from backend import automation_engine, auth, database, main, paper_automation as pa, run_pause, strategy_selection as sel
from backend.automation_engine import EntryEngine
from backend.paper import process_live_account, transaction
from backend import risk, venues
from backend.risk import EASTERN
from backend.tests import test_wave2_automation as wave2
from backend.tests.test_strategy_selection import ClaimBase, card, seed_cards
from backend.tests.test_wave2_automation import CLOCK, Case, trade


def _pause_after(test, run_id, row):
    state = run_pause.pause(test.db, run_id, now=CLOCK - timedelta(minutes=30))
    assert state["run"]["paused"] and state["run"]["enabled"]
    return run_id, row


class PausedStockExitTests(wave2.ExitEngineStockTests):
    """Every Tier-1 stock exit test again with the owning run paused: stops, trailing stops and targets still fire."""

    def position(self, **kwargs):
        return _pause_after(self, *super().position(**kwargs))


class PausedOptionExitTests(wave2.ExitEngineOptionTests):
    """The option exit tests (including the mandatory 0DTE flatten) with the owning run paused."""

    def position(self, **kwargs):
        return _pause_after(self, *super().position(**kwargs))


class PauseBase(ClaimBase):
    def setUp(self):
        super().setUp()
        seed_cards(self.db, [card("ema_cross")])
        # Selection rows are stamped with the same test clock as the claims (chosen_at orders the latest row).
        self.selection_clock = patch.object(sel, "datetime", wave2.Clock)
        self.selection_clock.start()
        self.addCleanup(self.selection_clock.stop)
        self.saved_supervisor = sel.SUPERVISOR
        sel.SUPERVISOR = sel.SelectionSupervisor()

    def tearDown(self):
        sel.SUPERVISOR = self.saved_supervisor
        super().tearDown()

    def run_row(self, run_id):
        return self.rows("SELECT * FROM paper_automation_runs WHERE id=?", run_id)[0]

    def events(self, run_id):
        return self.rows("SELECT * FROM automation_run_events WHERE run=? ORDER BY rowid", run_id)


class PauseTests(PauseBase):
    def reserve_webull_buy(self):
        run = self.auto_run(["ema"], ai_review=True)
        self.states = {"ema_cross": 1}
        job = self.claim(run, 6)
        ref = "entry-with-pending-cost"
        with transaction(self.db) as c:
            c.execute("INSERT INTO sandbox_book VALUES ('live', ?, '{}')", (sha256(b"fixture").hexdigest(),))
            c.execute("INSERT INTO tickets VALUES (?, 'live', 'AAPL', 'BUY', 7, '100', 'submitted', ?, ?)",
                      (ref, CLOCK.isoformat(), job["id"]))
            self.assertTrue(pa._reserve_routed_position(c, run, job["id"]))
        return run, ref

    def reopen_after_trailing_exit(self, average):
        _, ref = self.reserve_webull_buy()
        buy = {"ref": ref, "code": "AAPL", "side": "BUY", "status": "partially_filled",
               "filled_qty": "1", "price": "100"}
        snapshot = {"cash": "900", "broker_orders": [buy]}
        with transaction(self.db) as c:
            venues.save(c, "live", snapshot)
            c.execute("INSERT INTO tickets VALUES ('trailing-sale','live','AAPL','SELL',1,'103','filled',?,NULL)",
                      (CLOCK.isoformat(),))
            c.execute("""UPDATE automation_positions SET status='exiting', exit_ref='trailing-sale',
                         exit_state=json_set(exit_state, '$.state.initial_risk_per_unit', 2,
                             '$.state.stop', 103, '$.state.high_water', 110, '$.state.stop_reason', 'trailing_stop')
                         WHERE entry_ref=?""", (ref,))
        [row] = self.rows("SELECT * FROM automation_positions WHERE entry_ref=?", ref)
        self.assertEqual(pa._settle_exit(self.db, row, CLOCK), "closed")

        buy.update(filled_qty="2", price=average)
        with transaction(self.db) as c:
            venues.save(c, "live", snapshot)
        [row] = self.rows("SELECT * FROM automation_positions WHERE entry_ref=?", ref)
        self.assertEqual((row["status"], row["quantity"]), ("open", 1))
        return json.loads(row["exit_state"])["state"]

    def test_late_buy_after_trailing_exit_restarts_protection(self):
        # The second share cost 107, giving the two executions a cumulative average of 103.50.
        state = self.reopen_after_trailing_exit("103.50")
        self.assertEqual(state["entry_price"], 107)
        self.assertEqual((state["stop"], state["stop_reason"], state["high_water"]), (105, "stop_loss", 107))

    def test_late_buy_at_same_price_also_resets_trailing_high(self):
        state = self.reopen_after_trailing_exit("100")
        self.assertEqual((state["stop"], state["stop_reason"], state["high_water"]), (98, "stop_loss", 100))

    def test_terminal_buy_quantity_without_average_then_incremental_reports_after_sale(self):
        run, ref = self.reserve_webull_buy()
        [planned] = self.rows("SELECT * FROM automation_positions WHERE entry_ref=?", ref)
        buy = {"ref": ref, "code": "AAPL", "side": "BUY", "status": "cancelled", "filled_qty": "3", "price": None}
        snapshot = {"cash": "700", "broker_orders": [buy]}
        with transaction(self.db) as c:
            venues.save(c, "live", snapshot)
            venues.save(c, "live", snapshot)
        [row] = self.rows("SELECT * FROM automation_positions WHERE entry_ref=?", ref)
        self.assertEqual((row["status"], row["quantity"], row["exit_plan"]), ("open", 3, planned["exit_plan"]))
        self.assertIsNone(pa.automation_state(self.db, run)["positions"][0]["entry_price"])
        state = json.loads(row["exit_state"])["state"]
        self.assertEqual((state["quantity"], state["remaining_quantity"]), (3, 3))
        buy.update(filled_qty="4", price="105")
        with transaction(self.db) as c:
            venues.save(c, "live", snapshot)
            c.execute("INSERT INTO tickets VALUES ('partial-sale','live','AAPL','SELL',2,'110','filled',?,NULL)",
                      (CLOCK.isoformat(),))
            c.execute("UPDATE automation_positions SET status='exiting',exit_ref='partial-sale',"
                      "exit_state=json_set(exit_state,'$.pending',json(?)) WHERE entry_ref=?",
                      (json.dumps({"quantity": 2, "levels": 1}), ref))
        self.assertEqual(pa._settle_exit(self.db, row, CLOCK), "partial")
        buy.update(filled_qty="5", price=None)
        with transaction(self.db) as c:
            venues.save(c, "live", snapshot)
        self.assertIsNone(pa.automation_state(self.db, run)["positions"][0]["entry_price"])
        buy.update(filled_qty="7", price="108")
        with transaction(self.db) as c:
            venues.save(c, "live", snapshot)
            venues.save(c, "live", snapshot)
            buy.update(filled_qty="4", price="105")
            venues.save(c, "live", snapshot)
        [position] = self.rows("SELECT * FROM automation_positions WHERE entry_ref=?", ref)
        state = json.loads(position["exit_state"])["state"]
        self.assertEqual((position["status"], position["quantity"], Decimal(position["entry_price"])),
                         ("open", 5, Decimal("109.2")))
        self.assertEqual((state["quantity"], state["remaining_quantity"], state["scaled_levels_done"]), (7, 5, 1))
        self.assertGreaterEqual(state["stop"], json.loads(row["exit_state"])["state"]["stop"])

    def test_webull_partial_fill_is_protected_before_cancel_and_after_rejection(self):
        run_id = self.auto_run(["ema"], ai_review=True, horizon=None)
        self.states = {"ema_cross": 1}
        job = self.claim(run_id, 6)
        with transaction(self.db) as c:
            c.execute("INSERT INTO sandbox_book VALUES ('live', ?, '{}')", (sha256(b"fixture").hexdigest(),))
            c.execute("INSERT INTO tickets VALUES ('partial-entry', 'live', 'AAPL', 'BUY', 5, '100', "
                      "'submitted', ?, ?)", (CLOCK.isoformat(), job["id"]))
            pa._reserve_routed_position(c, run_id, job["id"])
        buy = {"ref": "partial-entry", "code": "AAPL", "side": "BUY", "status": "partially_filled",
               "filled_qty": "2", "price": "103", "filled_at": CLOCK.isoformat()}
        snapshot = {"cash": "800", "broker_orders": [buy]}
        with transaction(self.db) as c:
            venues.save(c, "live", snapshot)
        [held] = self.rows("SELECT * FROM automation_positions WHERE entry_ref='partial-entry'")
        self.assertEqual((held["status"], held["quantity"], held["entry_price"]), ("open", 2, "103"))
        self.assertGreater(json.loads(held["exit_plan"])["stop_loss"], 0)
        with patch.object(venues, "sandbox") as request:
            venues.cancel_paused_entries(self.db, "live", "fixture", snapshot)
            request.assert_called_once()
        with transaction(self.db) as c:
            buy.update(status="rejected", filled_qty="3")
            venues.save(c, "live", snapshot)
            venues.save(c, "live", snapshot)
        [held] = self.rows("SELECT quantity, status FROM automation_positions WHERE entry_ref='partial-entry'")
        self.assertEqual(held, {"quantity": 3, "status": "open"})

    def test_start_fresh_replaces_the_paused_run_with_saved_settings(self):
        run_id = self.auto_run(["ema"], ai_review=False)
        paused = run_pause.pause(self.db, run_id, now=CLOCK)
        with patch.object(sel, "preview_cached", side_effect=AssertionError("Pre-pause preview was reused")):
            fresh = run_pause.start_fresh(self.db, run_id, webull_paper=False)
        self.assertNotEqual(fresh["run"]["id"], run_id)
        self.assertFalse(fresh["run"]["paused"])
        for key in ("book", "interval", "horizon", "selection", "ai_review", "automation_mode", "legacy_mode"):
            self.assertEqual(fresh["run"][key], paused["run"][key])
        self.assertEqual([r["symbol"] for r in fresh["symbols"]], [r["symbol"] for r in paused["symbols"]])
        self.assertFalse(self.run_row(run_id)["enabled"])
        with self.assertRaisesRegex(ValueError, "not paused"):
            run_pause.start_fresh(self.db, run_id, webull_paper=False)

    def test_webull_cancels_only_open_automated_buys_and_waits_for_confirmation(self):
        run_id = self.auto_run(["ema"], ai_review=True)
        self.states = {"ema_cross": 1}
        job = self.claim(run_id, 6)
        with transaction(self.db) as c:
            c.execute("INSERT INTO sandbox_book VALUES ('live', ?, '{}')",
                      (sha256(b"test-identity").hexdigest(),))
            c.execute("INSERT INTO paper_automation_jobs (id,run_id,book,symbol,interval,strategy,candle,cutoff,status) "
                      "SELECT 'exit-job',run_id,book,symbol,interval,strategy,'other',cutoff,'submitted' "
                      "FROM paper_automation_jobs WHERE id=?", (job["id"],))
            c.executemany("INSERT INTO tickets VALUES (?, 'live', 'AAPL', ?, 1, '100', ?, ?, ?)", [
                ("auto-buy", "BUY", "submitted", CLOCK.isoformat(), job["id"]),
                ("auto-exit", "SELL", "submitted", CLOCK.isoformat(), "exit-job"),
                ("manual-buy", "BUY", "submitted", CLOCK.isoformat(), None),
                ("filled-buy", "BUY", "filled", CLOCK.isoformat(), None),
            ])
        run_pause.pause(self.db, run_id, now=CLOCK)
        orders = [{"ref": ref, "side": side, "status": status} for ref, side, status in [
            ("auto-buy", "BUY", "submitted"), ("auto-exit", "SELL", "submitted"),
            ("manual-buy", "BUY", "submitted"), ("filled-buy", "BUY", "filled"),
        ]]
        with patch.object(venues, "sandbox") as send:
            venues.cancel_paused_entries(self.db, "live", "test-identity", {"broker_orders": orders})
            send.assert_called_once()
            path, params, body = send.call_args.args
            self.assertEqual((path, params), ("orders/cancel", {}))
            self.assertEqual(json.loads(body)["client_order_id"], "auto-buy")
        with self.assertRaisesRegex(ValueError, "unresolved automated entries"):
            run_pause.resume(self.db, run_id, now=CLOCK)
        with transaction(self.db) as c:
            c.execute("UPDATE tickets SET status='cancelled' WHERE id='auto-buy'")
        self.assertNotEqual(run_pause.feasibility(self.db, run_id, now=CLOCK)["outcome"], "not_feasible")

    def test_pause_blocks_claims_reviews_and_selection_but_keeps_the_feed(self):
        run_id = self.auto_run(["ema"], ai_review=True)
        self.states = {"ema_cross": 1}
        waiting = self.claim(run_id, 6)
        self.assertEqual(waiting["status"], "awaiting_capture")
        state = run_pause.pause(self.db, run_id, now=CLOCK)
        self.assertTrue(state["run"]["paused"])
        self.assertEqual(state["run"]["pause"]["paused_by"], "owner")
        [job] = self.rows("SELECT status, reason FROM paper_automation_jobs WHERE id=?", waiting["id"])
        self.assertEqual(job["status"], "skipped")
        self.assertIn("Paused", job["reason"])

        def no_model(*args, **kwargs):
            raise AssertionError("A paused run made a model call.")
        pa.analyze_candle(self.db, run_id, waiting["id"], pa.AutomationAnalysis(), no_model)
        self.assertEqual(self.claim(run_id, 5), {"status": "paused"})
        engine = EntryEngine(self.db, decide=no_model, selector=sel.SUPERVISOR)
        self.assertEqual(engine.claim_pass(now=CLOCK), ([], []))
        self.assertEqual(engine.selection_due(now=CLOCK + timedelta(hours=2)), [])
        self.assertEqual(len(self.rows("SELECT 1 FROM paper_automation_jobs WHERE run_id=?", run_id)), 1)
        self.assertIn("AAPL", automation_engine.automation_symbols(self.db))       # still fed for exits
        self.assertEqual([e["kind"] for e in state["events"]], ["pause"])
        # Pausing twice is harmless; Stop still ends a paused run.
        run_pause.pause(self.db, run_id, now=CLOCK + timedelta(minutes=1))
        self.assertEqual(len(self.events(run_id)), 1)
        stopped = pa.stop_automation(self.db, run_id)
        self.assertFalse(stopped["run"]["enabled"])
        with self.assertRaisesRegex(ValueError, "stopped"):
            run_pause.resume(self.db, run_id, now=CLOCK)

    def test_pause_cancels_pending_entries_but_keeps_pending_exit_orders(self):
        run_id = self.auto_run(["ema"], horizon=None)
        self.states = {"ema_cross": 1}
        entry = self.claim(run_id, 6)
        self.assertEqual(entry["status"], "pending", entry)
        run = self.run_row(run_id)
        with transaction(self.db) as c:
            c.execute("""INSERT INTO paper_orders (id, account_id, request_id, symbol, action, side, quantity,
                         submitted_at, after_id, status) VALUES (900, 'live', 'exit-1', 'AAPL', 'sell', 'sell', 1,
                         ?, 0, 'pending')""", (CLOCK.isoformat(),))
            c.execute("""INSERT INTO paper_automation_jobs (id, run_id, book, symbol, interval, strategy, candle, cutoff,
                         status, order_id) VALUES ('exit-job', ?, 'live', 'AAPL', '1m', ?, '2026-12-15T15:00:00Z', ?,
                         'pending', 900)""", (run_id, run["strategy"], CLOCK.isoformat()))
        state = run_pause.pause(self.db, run_id, now=CLOCK)
        self.assertEqual(state["events"][0]["cancelled_entries"], 1)
        buy = self.rows("SELECT o.status, o.reason, j.status AS job FROM paper_orders o JOIN paper_automation_jobs j "
                        "ON j.order_id=o.id WHERE j.id=?", entry["id"])[0]
        self.assertEqual((buy["status"], buy["job"]), ("rejected", "skipped"))
        self.assertIn("paused", buy["reason"])
        sell = self.rows("SELECT status FROM paper_orders WHERE id=900")[0]
        self.assertEqual(sell["status"], "pending")
        self.assertEqual(self.rows("SELECT status FROM paper_automation_jobs WHERE id='exit-job'")[0]["status"],
                         "pending")
        events = pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=5))
        [position] = self.rows("SELECT id, status FROM automation_positions WHERE run=?", run_id)
        self.assertIn((position["id"], "cancelled"), events)

    def test_pause_and_resume_survive_a_restart(self):
        run_id = self.auto_run(["ema"])
        run_pause.pause(self.db, run_id, now=CLOCK - timedelta(minutes=3))
        # Backend restart: caches are empty and startup recovery runs; the paused run stays paused and observable.
        sel._ACTIVE.clear()
        sel.SUPERVISOR = sel.SelectionSupervisor()
        pa.stop_previous_runs(self.db)
        reattached = pa.active_run(self.db, "live")
        self.assertEqual(reattached["run"]["id"], run_id)
        self.assertTrue(reattached["run"]["paused"])
        engine = EntryEngine(self.db, selector=sel.SUPERVISOR)
        run_pause.beat(self.db, CLOCK - timedelta(hours=3))
        self.assertEqual(engine.recover(now=CLOCK), [])           # paused runs are left alone by the downtime check
        self.assertTrue(self.run_row(run_id)["paused_at"])
        state = run_pause.resume(self.db, run_id, expected="feasible_with_changes", now=CLOCK)
        self.assertFalse(state["run"]["paused"])
        self.assertEqual(self.run_row(run_id)["resumed_at"], CLOCK.isoformat(timespec="microseconds"))
        kinds = [(e["kind"], e["actor"]) for e in self.events(run_id)]
        self.assertEqual(kinds, [("pause", "owner"), ("resume", "owner")])
        resumed = self.events(run_id)[1]
        self.assertEqual(resumed["elapsed_seconds"], 180)
        self.assertIn(json.loads(resumed["feasibility_json"])["outcome"], ("feasible", "feasible_with_changes"))
        self.assertEqual([r["run"]["id"] for r in [pa.active_run(self.db, "live")]], [run_id])

    def test_resume_reseeds_states_and_never_replays_or_acts_on_a_stale_edge(self):
        run_id = self.auto_run(["ema"])
        self.states = {"ema_cross": -1}
        self.assertEqual(self.claim(run_id, 6)["status"], "no_order")
        run_pause.pause(self.db, run_id, now=self.now - timedelta(minutes=5))
        self.states = {"ema_cross": 1}                     # the strategy turned up while the run was paused
        run_pause.resume(self.db, run_id, now=self.now - timedelta(minutes=3))
        signal = json.loads(self.rows("SELECT signal_json FROM automation_signals WHERE run=?", run_id)[0]
                            ["signal_json"])
        self.assertTrue(signal["reseed"])
        self.assertEqual(self.claim(run_id, 5)["status"], "outside_run")       # closed while paused: not replayed
        seeded = self.claim(run_id, 3)
        self.assertEqual(seeded["status"], "no_order")
        self.assertIn("Re-seeded after the pause", seeded["reason"])
        self.assertEqual(self.claim(run_id, 2)["status"], "no_order")           # still up: no fresh transition
        self.states = {"ema_cross": 0}
        self.claim(run_id, 1)
        self.states = {"ema_cross": 1}
        self.now += timedelta(minutes=1)
        trade(self.db, "AAPL", 104.0, CLOCK + timedelta(seconds=59))
        with patch.object(wave2, "CLOCK", CLOCK + timedelta(minutes=1)):
            entered = self.claim(run_id, 1)
        self.assertEqual(entered["status"], "pending", entered)                # a fresh transition trades

    def test_registry_run_reseeds_too(self):
        state = pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book="live", strategy="MACD+RSI"))
        run_id = state["run"]["id"]
        with transaction(self.db) as c:
            c.execute("UPDATE paper_automation_runs SET started_at=? WHERE id=?", (self.start_at.isoformat(), run_id))
        self.states = {"MACD+RSI": -1}
        self.claim(run_id, 6)
        run_pause.pause(self.db, run_id, now=self.now - timedelta(minutes=5))
        self.states = {"MACD+RSI": 1}
        run_pause.resume(self.db, run_id, now=self.now - timedelta(minutes=3))
        seeded = self.claim(run_id, 3)
        self.assertEqual(seeded["status"], "no_order", seeded)


class FeasibilityTests(PauseBase):
    def paused_run(self, at=None):
        run_id = self.auto_run(["ema"])
        trade(self.db, "AAPL", 104.0, CLOCK - timedelta(seconds=2))
        run_pause.pause(self.db, run_id, now=at or CLOCK - timedelta(minutes=1))
        return run_id

    def test_feasible_short_pause_in_session(self):
        run_id = self.paused_run()
        result = run_pause.feasibility(self.db, run_id, now=CLOCK)
        self.assertEqual(result["outcome"], "feasible", result["checks"])
        self.assertEqual(result["changes"], [])
        self.assertEqual({c["key"] for c in result["checks"]},
                         {"elapsed", "session", "options", "selection", "positions", "data", "risk"})
        self.assertEqual(result["sessions_opened"], 0)
        self.assertEqual(result["max_paused_sessions"], 1)               # scalp default

    def test_feasible_with_changes_reselects_deterministically_and_queues_the_ai_check(self):
        run_id = self.paused_run()
        later = CLOCK + timedelta(minutes=45)
        result = run_pause.feasibility(self.db, run_id, now=later)
        self.assertEqual(result["outcome"], "feasible_with_changes")
        self.assertEqual(result["reselect"], ["AAPL"])
        text = " ".join(result["changes"])
        self.assertIn("deterministic re-selection", text)
        self.assertIn("newest data is", text)
        run_pause.resume(self.db, run_id, expected="feasible_with_changes", now=later)
        [row] = self.rows("SELECT trigger, source FROM strategy_selections WHERE run=? ORDER BY rowid DESC LIMIT 1",
                          run_id)
        self.assertEqual((row["trigger"], row["source"]), ("resume", "deterministic"))
        runs = automation_engine.active_runs(self.db)
        due = sel.SUPERVISOR.due(self.db, runs, later)
        self.assertEqual([(r["id"], s) for r, s, _ in due], [(run_id, "AAPL")])      # AI re-check queued at once

    def test_closed_market_resumes_at_the_next_open(self):
        run_id = self.paused_run()
        evening = datetime(2026, 12, 15, 16, 40, tzinfo=EASTERN)
        result = run_pause.feasibility(self.db, run_id, now=evening)
        self.assertEqual(result["market"]["state"], "after_close")
        self.assertIn("Wed Dec 16 09:30 ET", " ".join(result["changes"]))
        holiday = run_pause.market(datetime(2026, 12, 25, 12, 0, tzinfo=EASTERN))
        self.assertEqual(holiday["state"], "holiday")
        early = run_pause.market(datetime(2026, 12, 24, 10, 0, tzinfo=EASTERN))
        self.assertTrue(early["early_close"])
        self.assertIn("early close 13:00 ET", early["label"])

    def test_not_feasible_after_the_max_pause_age_and_it_is_configurable(self):
        run_id = self.paused_run()
        friday = CLOCK + timedelta(days=3)
        result = run_pause.feasibility(self.db, run_id, now=friday)
        self.assertEqual(result["outcome"], "not_feasible")
        self.assertEqual(result["sessions_opened"], 3)
        self.assertIn("start fresh", result["reasons"][0])
        with self.assertRaisesRegex(ValueError, "not feasible"):
            run_pause.resume(self.db, run_id, now=friday)
        self.assertTrue(self.run_row(run_id)["paused_at"])
        with patch.dict(os.environ, {run_pause.MAX_PAUSED_SESSIONS_ENV: "scalp=5,swing=9"}):
            self.assertEqual(run_pause.max_paused_sessions("scalp"), 5)
            self.assertEqual(run_pause.max_paused_sessions("intraday"), 2)
            self.assertNotEqual(run_pause.feasibility(self.db, run_id, now=friday)["outcome"], "not_feasible")
        with patch.dict(os.environ, {run_pause.MAX_PAUSED_SESSIONS_ENV: "junk"}):
            self.assertEqual(run_pause.max_paused_sessions("swing"), 5)

    def test_resume_refuses_when_the_check_got_worse_than_reviewed(self):
        run_id = self.paused_run()
        with self.assertRaisesRegex(ValueError, "changed since you reviewed"):
            run_pause.resume(self.db, run_id, expected="feasible", now=CLOCK + timedelta(minutes=45))
        self.assertTrue(self.run_row(run_id)["paused_at"])

    def test_positions_closed_meanwhile_and_risk_changes_are_listed(self):
        run_id = self.auto_run(["ema"], horizon=None)
        self.states = {"ema_cross": 1}
        self.claim(run_id, 6)
        trade(self.db, "AAPL", 104.0, CLOCK + timedelta(seconds=5))
        process_live_account(self.db)
        pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=6))
        run_pause.pause(self.db, run_id, now=CLOCK + timedelta(seconds=7))
        with transaction(self.db) as c:
            c.execute("UPDATE paper_accounts SET shares=0 WHERE id='live'")     # sold manually while paused
            pa.risk_level(c, "live", "conservative")
        pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=8))
        result = run_pause.feasibility(self.db, run_id, now=CLOCK + timedelta(seconds=9))
        by = {c["key"]: c for c in result["checks"]}
        self.assertEqual(by["positions"]["status"], "change")
        self.assertIn("closed while paused (position closed)", by["positions"]["detail"])
        self.assertEqual(by["risk"]["status"], "change")
        self.assertIn("balanced to conservative", by["risk"]["detail"])

    def test_webull_link_change_is_not_feasible(self):
        run_id = self.paused_run()
        with transaction(self.db) as c:
            c.execute("UPDATE automation_run_events SET context_json=json_set(context_json, '$.webull', 'abc') "
                      "WHERE run=?", (run_id,))
        result = run_pause.feasibility(self.db, run_id, now=CLOCK)
        self.assertEqual(result["outcome"], "not_feasible")
        self.assertIn("Webull paper link changed", result["reasons"][0])


class OptionFeasibilityTests(Case):
    def option_run(self, code):
        with transaction(self.db) as c:
            c.execute("INSERT OR REPLACE INTO contracts VALUES ('live', ?, 1, '200', '2.0', ?)",
                      (code, CLOCK.isoformat()))
        run_id, _ = self.position(code=code, instrument="option", entry=2.0, quantity=1,
                                  plan=risk.build_exit_plan(2.0, stop_pct=0.25, take_profit_pct=0.3))
        run_pause.pause(self.db, run_id, now=CLOCK - timedelta(minutes=1))
        return run_id

    def test_expired_option_makes_the_run_not_feasible(self):
        run_id = self.option_run("SPY261211C00500000")
        result = run_pause.feasibility(self.db, run_id, now=CLOCK)
        self.assertEqual(result["outcome"], "not_feasible")
        self.assertIn("expired on 2026-12-11", " ".join(result["reasons"]))

    def test_zero_dte_before_and_after_the_flatten_cutoff(self):
        run_id = self.option_run("SPY261215C00500000")
        before = run_pause.feasibility(self.db, run_id, now=CLOCK)
        options = next(c for c in before["checks"] if c["key"] == "options")
        self.assertEqual(options["status"], "change")
        self.assertIn("15:30 ET still applies", options["detail"])
        after = run_pause.feasibility(self.db, run_id, now=datetime(2026, 12, 15, 15, 40, tzinfo=EASTERN))
        self.assertEqual(after["outcome"], "not_feasible")
        self.assertIn("past the 15:30 ET flatten cutoff", " ".join(after["reasons"]))

    def test_early_close_advances_the_0dte_cutoff(self):
        run_id = self.option_run("SPY261224C00500000")
        then = datetime(2026, 12, 24, 12, 58, tzinfo=EASTERN)
        result = run_pause.feasibility(self.db, run_id, now=then)
        self.assertIn("12:55 ET flatten cutoff", " ".join(result["reasons"]))


class DowntimeTests(PauseBase):
    def test_failed_write_after_passing_feasibility_fails_closed(self):
        run_id = self.auto_run(["ema"])
        verdict = {"outcome": "feasible"}
        with patch.object(run_pause, "feasibility", return_value=verdict), \
                patch.object(run_pause, "_apply", side_effect=RuntimeError("fixture write failure")):
            result = run_pause.recover_downtime(self.db, now=CLOCK, since=CLOCK - timedelta(minutes=8))
        self.assertEqual(result, [(run_id, "not_feasible")])
        self.assertEqual(self.run_row(run_id)["paused_by"], "system")
        self.assertTrue(run_pause.recovery_blocks_entries(self.db, run_id))

    def test_downtime_venue_change_stays_blocked_after_system_pause(self):
        run_id = self.auto_run(["ema"])
        run_pause.beat(self.db, CLOCK)
        with transaction(self.db) as c:
            c.execute("INSERT INTO sandbox_book VALUES ('live', 'changed-link', '{}')")
        later = CLOCK + timedelta(minutes=10)
        self.assertEqual(EntryEngine(self.db).recover(now=later), [(run_id, "not_feasible")])
        with self.assertRaisesRegex(ValueError, "Webull paper link changed"):
            run_pause.resume(self.db, run_id, now=later)

    def test_downtime_compares_the_checkpointed_risk_level(self):
        run_id = self.auto_run(["ema"])
        run_pause.beat(self.db, CLOCK)
        with transaction(self.db) as c:
            pa.risk_level(c, "live", "conservative")
        result = run_pause.feasibility(self.db, run_id, since=CLOCK, now=CLOCK + timedelta(minutes=10))
        self.assertIn("Risk level changed from balanced to conservative", " ".join(result["changes"]))

    def test_failing_check_after_downtime_pauses_the_run_with_the_reason(self):
        run_id = self.auto_run(["ema"])
        with transaction(self.db) as c:
            c.execute("UPDATE paper_automation_runs SET started_at=? WHERE id=?",
                      ((CLOCK - timedelta(days=4)).isoformat(), run_id))
        run_pause.beat(self.db, CLOCK - timedelta(days=3))
        engine = EntryEngine(self.db, selector=sel.SUPERVISOR)
        self.assertEqual(engine.recover(now=CLOCK), [(run_id, "not_feasible")])
        row = self.run_row(run_id)
        self.assertEqual((row["enabled"], row["paused_by"]), (1, "system"))
        self.assertEqual(row["paused_at"], (CLOCK - timedelta(days=3)).isoformat(timespec="microseconds"))
        self.assertIn("Backend was down for 3 d", row["pause_reason"])
        state = pa.automation_state(self.db, run_id)
        self.assertEqual(state["run"]["pause"]["paused_by"], "system")
        self.assertEqual(state["events"][0]["kind"], "auto_pause")
        self.assertEqual(state["events"][0]["outcome"], "not_feasible")
        self.assertEqual(run_pause.last_beat(self.db), CLOCK)

    def test_passing_check_continues_with_reseeded_states_and_no_replay(self):
        run_id = self.auto_run(["ema"])
        self.states = {"ema_cross": -1}
        self.claim(run_id, 6)
        with transaction(self.db) as c:
            c.execute("UPDATE paper_automation_runs SET started_at=? WHERE id=?",
                      ((CLOCK - timedelta(hours=3)).isoformat(), run_id))
        run_pause.beat(self.db, CLOCK - timedelta(hours=2, minutes=30))
        engine = EntryEngine(self.db, selector=sel.SUPERVISOR)
        [(seen, outcome)] = engine.recover(now=CLOCK - timedelta(minutes=4))
        self.assertEqual(seen, run_id)
        self.assertNotEqual(outcome, "not_feasible")
        row = self.run_row(run_id)
        self.assertIsNone(row["paused_at"])
        self.assertEqual(row["resumed_at"], (CLOCK - timedelta(minutes=4)).isoformat(timespec="microseconds"))
        [event] = self.events(run_id)
        self.assertEqual((event["kind"], event["actor"], event["elapsed_seconds"]), ("continue", "system", 8760))
        self.states = {"ema_cross": 1}
        self.assertEqual(self.claim(run_id, 5)["status"], "outside_run")
        self.assertIn("Re-seeded", self.claim(run_id, 3)["reason"])

    def test_short_gap_is_not_downtime(self):
        run_id = self.auto_run(["ema"])
        run_pause.beat(self.db, CLOCK - timedelta(seconds=40))
        self.assertEqual(EntryEngine(self.db, selector=sel.SUPERVISOR).recover(now=CLOCK), [])
        self.assertEqual(self.events(run_id), [])


@pytest.mark.thread
class RouteTests(PauseBase):
    def setUp(self):
        super().setUp()
        self.feed = patch.object(main.app.state, "feed", type("Feed", (), {"db_path": self.db})(), create=True)
        self.feed.start()

    def tearDown(self):
        self.feed.stop()
        super().tearDown()

    def test_pause_feasibility_resume_and_recheck_while_paused(self):
        run_id = self.auto_run(["ema"])
        client = TestClient(main.app, base_url="http://127.0.0.1:8001")
        route = f"/api/paper/automation/{run_id}"
        with patch.object(run_pause, "_now", side_effect=lambda now=None: now or CLOCK):
            response = client.post(f"{route}/pause")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()["run"]["paused"])
            response = client.post(f"{route}/selection/recheck", json={})
            self.assertEqual(response.status_code, 409)
            self.assertIn("paused", response.json()["detail"])
            response = client.get(f"{route}/feasibility")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIn(response.json()["outcome"], run_pause.OUTCOMES)
            self.assertEqual(client.post(f"{route}/resume", json={}).status_code, 422)
            self.assertEqual(client.post(f"{route}/resume", json={"expected": "nope"}).status_code, 422)
            response = client.post(f"{route}/resume", json={"expected": "feasible_with_changes"})
            self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(client.get("/api/paper/automation/00000000-0000-4000-8000-000000000000/feasibility").status_code, 404)


@pytest.fixture
def http(tmp_path, monkeypatch):
    path = tmp_path / "accounts.sqlite3"
    database.migrate_database(path)
    monkeypatch.setattr(main.app.state, "feed", SimpleNamespace(db_path=path), raising=False)
    auth._failures.clear()
    return path, TestClient(main.app, base_url="http://127.0.0.1:8001")


@pytest.mark.thread
def test_pause_and_resume_routes_are_guarded_like_stop(http):
    path, client = http
    owner = client.post("/api/auth/sign-up", json={"display_name": "Morgan Lee", "login": "morgan@example.test",
                                                   "password": "Rudder!Lake7"}).json()["account"]["id"]
    with closing(sqlite3.connect(path)) as connection:
        book = connection.execute("SELECT id FROM paper_portfolios WHERE profile_id=?", (owner,)).fetchone()[0]
    run_id = pa.start_automation(path, pa.AutomationStart(legacy_mode=True, symbol="SPY", book=book, mode="sma"))["run"]["id"]
    client.post("/api/auth/sign-out")
    for route in ("pause", "resume", "stop"):
        assert client.post(f"/api/paper/automation/{run_id}/{route}", json={}).status_code == 401, route
    client.post("/api/auth/sign-up", json={"display_name": "Other", "login": "other-user", "password": "Rudder!Lake7"})
    for route in ("pause", "resume"):
        assert client.post(f"/api/paper/automation/{run_id}/{route}", json={}).status_code == 403, route
    client.post("/api/auth/sign-out")
    client.post("/api/auth/sign-in", json={"login": "morgan@example.test", "password": "Rudder!Lake7"})
    foreign = client.post(f"/api/paper/automation/{run_id}/pause", json={},
                          headers={"Origin": "https://evil.example"})
    assert foreign.status_code == 403
    paused = client.post(f"/api/paper/automation/{run_id}/pause", json={})
    assert paused.status_code == 200 and paused.json()["run"]["paused"]
    assert client.get(f"/api/paper/automation/{run_id}/feasibility").status_code == 200


def test_v9_database_gains_pause_storage(tmp_path):
    path = tmp_path / "v9.sqlite3"
    with patch.object(database, "SCHEMA_VERSION", 9):
        database.migrate_database(path)
    database.migrate_database(path)
    with closing(sqlite3.connect(path)) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(paper_automation_runs)")}
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"paused_at", "paused_by", "pause_reason", "resumed_at"} <= columns
    assert {"automation_run_events", "engine_heartbeat"} <= tables
