"""Fixed clocks, disposable SQLite, and explicit barriers at mocked venue boundaries."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from threading import Barrier, Event
from unittest.mock import patch

import pytest

from backend import exits, option_chain, paper_automation as pa, risk, run_pause, venues
from backend.paper import process_live_account, submit_order, transaction
from backend.tests.test_wave2_automation import CLOCK, Case, Clock, trade


class ScalpOptionsTests(Case):
    CODE = "SPY261221P00500000"

    def test_protected_plan_uses_frozen_atr_delta_and_entry_session(self):
        profile = exits.default_profile("scalp")
        cfg = dict(allow_0dte=False, risk_overrides={}, exit_profile=profile.to_dict())
        at = datetime(2026, 12, 18, 17, tzinfo=UTC)
        ms = risk.to_ms(at)
        quote = dict(option_chain.contract(self.CODE), bid=2.00, ask=2.04, bid_size=50, ask_size=50,
                     volume=5000, open_interest=6000, delta=-0.25, time=ms, quote_time_ms=ms)
        bars = [dict(timestamp=f"2026-12-18T16:{i:02}:00Z", high=501, low=499, close=500) for i in range(20)]
        facts = dict(symbol="SPY", sma={"crossover": "down"}, interval="1m",
                     candle_timestamp=bars[-1]["timestamp"],
                     account=dict(value="25000", cash="25000", option_power="25000", positions=[]))
        chain = dict(spot=500, spot_time=ms, contracts=[quote])
        snapshot = {"candles": bars}
        with patch.object(option_chain, "chain", return_value=chain), \
                patch.object(option_chain, "executable", return_value=Decimal("2.04")):
            candidate = pa._option_plan(self.db, facts, cfg, "balanced", "down", now=at, snapshot=snapshot)
            plan = risk.ExitPlan.from_dict(candidate["exit_plan"])
            self.assertEqual((plan.stop_loss, plan.take_profit, plan.trail_distance), (1.54, 2.79, None))
            self.assertEqual((plan.premium_atr, plan.max_hold_seconds, candidate["quantity"]), (0.5, 720, 4))
            self.assertEqual(plan.time_cutoff.astimezone(UTC), at.replace(hour=20, minute=55))
            filled = pa._rebase(plan, "option", "2.00")
            self.assertEqual((filled.stop_loss, filled.take_profit), (1.5, 2.75))
            result = risk.evaluate_exit(filled, {"bid": 1.99, "ask": 2.02}, high_water=2.51)
            self.assertEqual(result.reason, "breakeven_stop")
            quote["delta"] = None
            skipped = pa._option_plan(self.db, facts, cfg, "balanced", "down", now=at, snapshot=snapshot)
            self.assertIn("option_delta_unavailable", skipped["reason"])

    def test_zero_dte_scalp_keeps_early_close_flatten_time(self):
        at = datetime(2026, 11, 27, 15, tzinfo=UTC)
        profile = exits.default_profile("scalp")
        cfg = {"exit_profile": profile.to_dict()}
        window = pa.entry_deadline(cfg, at)
        self.assertEqual(window[1], at.replace(hour=17, minute=55))
        quote = dict(option_chain.contract("SPY261127C00500000"), delta=0.5, bid=1.98, ask=2.02)
        result = pa.option_strategy.size_and_plan(
            quote, Decimal("2.02"), 25000, risk_pct=0.01, now=at,
            scalp=dict(profile=profile, underlying_atr=0.8, time_cutoff=window[1], max_hold_seconds=720))
        self.assertTrue(result["exit_plan"].zero_dte)
        self.assertEqual(result["exit_plan"].time_cutoff.astimezone(UTC), window[1])

    def test_trail_sizing_uses_initial_effective_stop(self):
        profile = exits.ExitProfile(horizon="scalp", stop_atr=2, target_atr=3, trail_atr=1)
        plan = pa.option_strategy.size_and_plan(
            dict(option_chain.contract(self.CODE), delta=-0.5, bid=1.98, ask=2.02), Decimal("2.02"),
            25000, risk_pct=0.01, now=CLOCK, scalp=dict(profile=profile, underlying_atr=0.8,
                                                       time_cutoff=None, max_hold_seconds=None))
        self.assertEqual((plan["quantity"], plan["sizing"]["stop_distance"]), (5, 0.4))
        self.assertEqual(plan["exit_plan"].stop_loss, 1.22)

    def test_old_scalp_position_keeps_stop_and_exits_on_clock_with_no_quote(self):
        opened = datetime(2026, 12, 18, 17, tzinfo=UTC)
        run_id, row = self.position(code=self.CODE, instrument="option", entry=2.0, opened=opened,
                                    plan=risk.build_exit_plan(2, stop_pct=0.35, trail_pct=0.20,
                                                              expiry="2026-12-21"))
        with transaction(self.db) as c:
            c.execute("UPDATE automation_run_settings SET exit_profile=? WHERE run=?",
                      (json.dumps(exits.default_profile("scalp").to_dict()), run_id))
            c.execute("UPDATE automation_positions SET created_at=? WHERE id=?", (opened.isoformat(), row["id"]))
        row = self.rows("SELECT * FROM automation_positions")[0]
        self.assertIsNone(pa._evaluate(self.db, row, opened + timedelta(minutes=11, seconds=59), {})[0])
        result, _, _ = pa._evaluate(self.db, row, opened + timedelta(minutes=12), {})
        self.assertEqual((result.reason, result.active_stop), ("max_hold", 1.3))
        late_fill = dict(row, opened_at=opened.replace(hour=20, minute=50).isoformat())
        result, _, _ = pa._evaluate(self.db, late_fill, opened.replace(hour=20, minute=55), {})
        self.assertEqual(result.reason, "session_flatten")


class LocalExposureTests(Case):
    def test_stock_gap_through_cap_rejects_the_pending_entry_at_fill_time(self):
        run_id = self.start(mode="sma")["run"]["id"]
        with transaction(self.db) as c:
            c.execute("UPDATE paper_accounts SET cash='1000' WHERE id='live'")
            run = pa._run(c, run_id)
            order = submit_order(c, "live", "AAPL", "buy", "reserved", 2, None)
            c.execute("""INSERT INTO paper_automation_jobs
                         (id,run_id,book,symbol,interval,strategy,candle,cutoff,status,order_id)
                         VALUES ('reserved',?,'live','AAPL','1m',?,?,?,'pending',?)""",
                      (run_id, run["strategy"], CLOCK.isoformat(), CLOCK.isoformat(), order["id"]))
        trade(self.db, "AAPL", 101, CLOCK + timedelta(seconds=1))
        process_live_account(self.db)
        [stored] = self.rows("SELECT status, reason FROM paper_orders WHERE id=?", order["id"])
        self.assertEqual(stored["status"], "rejected")
        self.assertIn("20%", stored["reason"])
        self.assertEqual(self.rows("SELECT * FROM paper_fills"), [])


class VenueRaceTests(Case):
    def setUp(self):
        super().setUp()
        self.run_id = self.start(mode="sma")["run"]["id"]
        self.snapshot = dict(cash="25000", value="25000", option_power="25000", position_details=[], broker_orders=[])
        with transaction(self.db) as c:
            c.execute("INSERT INTO sandbox_book VALUES ('live', ?, ?)",
                      (sha256(b"fixture").hexdigest(), json.dumps(self.snapshot)))
        for stub in (
            patch.object(venues, "datetime", Clock),
            patch.object(venues, "refresh", return_value=("fixture", self.snapshot)),
            patch.object(venues.options, "listed", side_effect=lambda _, option_symbols: [{"symbol": option_symbols}]),
            patch.object(venues.options, "quotes", side_effect=lambda _, codes: self.quotes(codes)),
            patch.object(venues.options, "executable", return_value=Decimal("2.00")),
            patch.object(pa, "_last_trade", return_value={"source_time_ms": risk.to_ms(CLOCK)}),
        ):
            stub.start()
            self.addCleanup(stub.stop)

    def quotes(self, codes):
        ms = risk.to_ms(CLOCK)
        return {code: dict(bid=1.98, ask=2.00, bid_size=50, ask_size=50, volume=5000,
                           open_interest=5000, quote_time_ms=ms, recv_ts_ms=ms) for code in codes}

    def job(self, ref, code, symbol):
        plan = risk.build_exit_plan(2, stop_pct=0.35, expiry="2026-12-21").to_dict()
        facts = dict(sma={"crossover": "up"}, allowed_order=dict(action="buy", code=code, instrument="option", max_quantity=99,
                                        position_id=None),
                     option_plan=dict(code=code, exit_plan=plan))
        with transaction(self.db) as c:
            run = pa._run(c, self.run_id)
            c.execute("INSERT INTO decision_snapshots VALUES (?, ?)", (ref, json.dumps({"facts": facts})))
            c.execute("""INSERT INTO paper_automation_jobs
                         (id,run_id,book,symbol,interval,strategy,candle,cutoff,status,snapshot_id)
                         VALUES (?,?,'live',?,'1m',?,?,?,'routing',?)""",
                      (ref, self.run_id, symbol, run["strategy"], ref, CLOCK.isoformat(), ref))
        return code, ref

    def buy(self, code, ref, qty=2):
        return venues.submit(self.db, "live", code, True, "BUY", qty, Decimal("2.00"), ref, job=ref)

    def test_two_strikes_compete_for_same_underlying(self):
        self.race_buys(("SPY261221C00500000", "SPY"), ("SPY261221C00501000", "SPY"), "managed exposure")

    def test_two_underlyings_compete_for_fifth_position_slot(self):
        self.snapshot["position_details"] = [{"symbol": symbol, "shares": 1} for symbol in ("AAPL", "AMZN", "XOM", "JPM")]
        with transaction(self.db) as c:
            venues.save(c, "live", self.snapshot)
        self.race_buys(("SPY261221C00500000", "SPY"), ("QQQ261221C00501000", "QQQ"), "5-position cap")

    def race_buys(self, first, second, refusal):
        arrived = Barrier(2)
        order_calls = []

        def sandbox(path, *_):
            if path == "orders/preview":
                arrived.wait(timeout=5)
                return {"estimated_cost": "400"}
            order_calls.append(path)
            return {"accepted": True}

        jobs = [self.job(str(index), *entry) for index, entry in enumerate((first, second))]
        with patch.object(venues, "sandbox", side_effect=sandbox), ThreadPoolExecutor(max_workers=2) as pool:
            submissions = [pool.submit(self.buy, *args) for args in jobs]
            results = []
            for submission in submissions:
                try:
                    results.append(submission.result(timeout=8)[0])
                except ValueError as exc:
                    self.assertIn(refusal, str(exc))
        self.assertEqual(results, ["submitted"])
        self.assertEqual(order_calls, ["orders/place"])
        self.assertEqual(self.rows("SELECT status FROM automation_positions"), [{"status": "pending"}])

    def test_position_cap_uses_contract_multiplier_at_dispatch(self):
        args = self.job("oversized", "SPY261221C00500000", "SPY")
        with patch.object(venues, "sandbox", return_value={"estimated_cost": "5200"}) as sandbox, \
                pytest.raises(ValueError, match="20%"):
            self.buy(*args, qty=26)
        self.assertEqual([call.args[0] for call in sandbox.call_args_list], ["orders/preview"])

    def test_working_scalp_entry_is_cancelled_at_frozen_session_cutoff(self):
        args = self.job("expired", "SPY261221C00500000", "SPY")
        with patch.object(venues, "sandbox", return_value={"estimated_cost": "400"}):
            self.buy(*args)
        [row] = self.rows("SELECT exit_plan FROM automation_positions")
        plan = dict(json.loads(row["exit_plan"]), premium_atr=0.5, time_cutoff=CLOCK.isoformat())
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET exit_plan=?", (json.dumps(plan),))
        self.snapshot["broker_orders"] = [dict(ref="expired", side="BUY", status="submitted", filled_qty=0)]
        with patch.object(venues, "sandbox") as sandbox:
            venues.cancel_paused_entries(self.db, "live", "fixture", self.snapshot)
            sandbox.assert_called_once()
            self.assertEqual(sandbox.call_args.args[0], "orders/cancel")
        self.assertEqual(self.rows("SELECT status FROM tickets"), [{"status": "submitted"}])

    def test_pause_commits_while_preview_is_in_flight(self):
        preview, release = Event(), Event()

        def sandbox(path, *_):
            self.assertEqual(path, "orders/preview")
            preview.set()
            self.assertTrue(release.wait(timeout=5))
            return {"estimated_cost": "400"}

        args = self.job("paused", "SPY261221C00500000", "SPY")
        with patch.object(venues, "sandbox", side_effect=sandbox), ThreadPoolExecutor() as pool:
            submission = pool.submit(self.buy, *args)
            try:
                self.assertTrue(preview.wait(timeout=5))
                self.assertTrue(run_pause.pause(self.db, self.run_id, now=CLOCK)["run"]["paused"])
            finally:
                release.set()
            with pytest.raises(ValueError, match="Stopped or expired"):
                submission.result(timeout=5)
        self.assertEqual(self.rows("SELECT id FROM tickets"), [])

    def test_pause_waits_for_dispatch_that_already_claimed_the_order(self):
        placing, release, pause_entered = Event(), Event(), Event()
        original_lock = venues.entry_dispatch_lock

        @contextmanager
        def lock(db, book):
            if placing.is_set():
                pause_entered.set()
            with original_lock(db, book):
                yield

        def sandbox(path, *_):
            if path == "orders/preview":
                return {"estimated_cost": "400"}
            placing.set()
            self.assertTrue(release.wait(timeout=5))
            self.assertIsNone(self.rows("SELECT paused_at FROM paper_automation_runs")[0]["paused_at"])
            return {"accepted": True}

        args = self.job("dispatch", "SPY261221C00500000", "SPY")
        with patch.object(venues, "sandbox", side_effect=sandbox), \
                patch.object(venues, "entry_dispatch_lock", lock), ThreadPoolExecutor(max_workers=2) as pool:
            submission = pool.submit(self.buy, *args)
            try:
                self.assertTrue(placing.wait(timeout=5))
                pause = pool.submit(run_pause.pause, self.db, self.run_id, now=CLOCK)
                self.assertTrue(pause_entered.wait(timeout=5))
                self.assertFalse(pause.done())
            finally:
                release.set()
            self.assertEqual(submission.result(timeout=5)[0], "submitted")
            self.assertTrue(pause.result(timeout=5)["run"]["paused"])
        self.assertEqual(self.rows("SELECT status FROM tickets"), [{"status": "submitted"}])

    def test_stop_and_reversal_can_claim_one_sell_with_terminal_partial_fill(self):
        args = self.job("entry", "SPY261221C00500000", "SPY")
        with patch.object(venues, "sandbox", return_value={"estimated_cost": "400"}):
            self.buy(*args, qty=4)
        base_order = dict(ref="entry", side="BUY", code=args[0], price="2", filled_at=CLOCK.isoformat())
        self.snapshot["broker_orders"] = [dict(base_order, status="partially_filled", filled_qty=2)]
        with transaction(self.db) as c:
            venues.save(c, "live", self.snapshot)
        row = self.rows("SELECT * FROM automation_positions")[0]
        self.assertEqual((row["quantity"], row["status"]), (2, "open"))

        self.snapshot["position_details"] = [{"symbol": args[0], "shares": 2}]
        self.snapshot["open_order_keys"] = [["OPTION", args[0]]]

        def sandbox(path, _, body):
            if path == "orders/preview":
                return {"estimated_cost": "400"}
            claimed.set()
            self.assertTrue(release.wait(timeout=5))
            [ticket] = self.rows("SELECT id, code, qty FROM tickets WHERE side='SELL'")
            self.assertEqual((ticket["code"], ticket["qty"]), (args[0], 2))
            self.assertEqual(self.rows("SELECT exit_ref FROM automation_positions")[0]["exit_ref"], ticket["id"])
            return {"accepted": True}

        stop = risk.ExitDecision("exit", "stop_loss", 1.30)
        reversal = risk.ExitDecision("exit", "signal_reversal")
        claimed, release = Event(), Event()
        with patch.object(venues, "sandbox", side_effect=sandbox), ThreadPoolExecutor() as pool:
            selling = pool.submit(pa._route_exit, self.db, row, stop, self.quotes([args[0]]), venues.submit, CLOCK)
            try:
                self.assertTrue(claimed.wait(timeout=5))
                self.assertIsNone(pa._route_exit(self.db, row, reversal, {}, venues.submit, CLOCK))
            finally:
                release.set()
            self.assertEqual(selling.result(timeout=5), "submitted")
        [ticket] = self.rows("SELECT id FROM tickets WHERE side='SELL'")
        sell = dict(ref=ticket["id"], side="SELL", code=args[0], status="partially_filled", price="1.98", filled_qty=1)
        with transaction(self.db) as c:
            self.snapshot["broker_orders"] = [sell, dict(base_order, status="cancelled", filled_qty=3)]
            venues.save(c, "live", self.snapshot)
            self.snapshot["broker_orders"] = [dict(sell, status="cancelled", price=None, filled_qty=None)]
            venues.save(c, "live", self.snapshot)
        # More may have filled since the partial report: nothing is settled until the final quantity is stated.
        self.assertIsNone(pa._settle_exit(self.db, row, CLOCK))
        with transaction(self.db) as c:
            self.snapshot["broker_orders"] = [dict(sell, status="cancelled", price=None)]
            venues.save(c, "live", self.snapshot)
        self.assertEqual(pa._settle_exit(self.db, row, CLOCK), "partial")
        self.assertIsNone(pa._settle_exit(self.db, row, CLOCK))
        self.assertEqual(self.rows("SELECT quantity, status FROM automation_positions"),
                         [{"quantity": 2, "status": "open"}])
