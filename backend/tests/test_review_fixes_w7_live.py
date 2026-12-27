"""Wave 7 review fixes in the live paper engine (fix-w7-live).

HIGH 2   a strategy crossover sell never doubles an exit the exit engine owns (profile-managed positions), and no
         second exit order is sent while one exit order for a managed position is pending.
HIGH 5   the overnight refusal (swing / flatten "none" without INVEST_ALLOW_OVERNIGHT=1) happens before any order
         on every live entry path, including routed option / Webull entries, and at start.
MEDIUM 9 a zero_dte flatten profile flattens at 15:30 ET on time alone (no fresh trade needed).
HIGH 4a  sweep strategy names (ema_cross, sma_cross, vwap, orb, adx) start live runs; params are applied or
         rejected explicitly, never silently ignored.

Fake clock, recorded trades only, no network and no model calls.
"""
from datetime import UTC, datetime, timedelta
import json
import os
from unittest.mock import patch
from uuid import uuid4

from pydantic import ValidationError

from backend import exits, indicators, paper_automation as pa, recommend, risk, sweep
from backend.decisions import SnapshotRequest
from backend.paper import stamp, transaction
from backend.tests.test_exit_engine import ProfileCase, custom, profile_state
from backend.tests.test_wave2_automation import CLOCK, trade

ENTRY_CANDLE_AFTER = "2026-12-15T15:45:00Z"      # after profile_state's entry candle (14:00Z)


class LiveCase(ProfileCase):
    def managed(self, profile, *, opened, qty=10, interval="1m", **start):
        """ProfileCase.managed, starting the run with the same horizon and interval as the managed position."""
        if "horizon" not in start:
            return super().managed(profile, opened=opened, qty=qty, interval=interval, **start)
        run_id = self.start(mode="sma", interval=interval, **start)["run"]["id"]
        data = profile_state(profile, qty=qty, interval=interval)
        return run_id, self.insert_managed(run_id, data, opened)

    def insert_managed(self, run_id, data, opened):
        qty = int(data["state"]["quantity"])
        plan = risk.build_exit_plan(100.0, stop_distance=data["state"]["initial_risk_per_unit"])
        with transaction(self.db) as c:
            run = pa._run(c, run_id)
            pa._insert_position(c, run, {"id": None, "symbol": "AAPL"}, code="AAPL", instrument="stock",
                                venue="local", quantity=qty, entry_price=100.0, plan=plan, sizing={},
                                gates={"ok": True, "reasons": []}, opened_at=opened.isoformat(), exit_state=data)
            c.execute("UPDATE paper_accounts SET shares=?, cost_basis=? WHERE id='live'", (qty, str(100.0 * qty)))
        return self.rows("SELECT * FROM automation_positions WHERE run=?", run_id)[0]

    def job(self, run_id, *, status="awaiting_capture", snapshot_id=None, interval=None,
            candle="2026-12-15T15:58:00Z"):
        job_id = uuid4().hex
        with transaction(self.db) as c:
            run = pa._run(c, run_id)
            c.execute("""INSERT INTO paper_automation_jobs (id, run_id, book, symbol, interval, strategy, candle,
                         cutoff, cursor, snapshot_id, status) VALUES (?, ?, ?, 'AAPL', ?, ?, ?, ?, NULL, ?, ?)""",
                      (job_id, run_id, run["book"], interval or run["interval"], run["strategy"], candle,
                       stamp(CLOCK - timedelta(seconds=30)), snapshot_id, status))
        return job_id

    def crossover(self, run_id, signal="down", shares=None):
        """Run _apply_indicator for one deterministic crossover candle (the live path claim_candle uses)."""
        job_id = self.job(run_id)
        shares = self.shares() if shares is None else shares
        snapshot = {"missing": [], "facts": {
            "signal": {"crossover": signal}, "sma": {"crossover": signal}, "market_data": "observed",
            "account": {"shares": shares}, "order_size": 1, "sell_size": shares, "close": 100.0}}
        with transaction(self.db) as c:
            return pa._apply_indicator(c, run_id, job_id, snapshot, "SMA", cfg=pa._settings(c, run_id),
                                       level="balanced")

    def set_shares(self, shares):
        with transaction(self.db) as c:
            c.execute("UPDATE paper_accounts SET shares=? WHERE id='live'", (shares,))


class CrossoverSellOwnershipTests(LiveCase):
    """HIGH 2: the exit engine alone exits profile-managed positions."""

    def test_reviewer_repro_intraday_profile_single_sell_of_managed_quantity(self):
        base = CLOCK.replace(second=0) - timedelta(minutes=4)
        run_id, row = self.managed(exits.default_profile("intraday"), opened=base, qty=10,
                                   horizon="intraday", interval="15m")
        self.set_shares(20)                                   # 10 managed + 10 held outside the run
        job = self.crossover(run_id, "down")
        self.assertEqual(job["status"], "no_order", job)
        self.assertIn("exit engine", job["reason"])
        self.assertEqual(self.sells(), [])
        # The engine owns the exit: signal_reversal is enabled in the intraday profile.
        with transaction(self.db) as c:
            pa._store_signal(c, run_id, "AAPL", {"candle": ENTRY_CANDLE_AFTER, "signal": -1, "regime": "trend"})
        trade(self.db, "AAPL", 100.5, CLOCK - timedelta(seconds=20))
        self.assertEqual(pa.monitor_exits(self.db, now=CLOCK - timedelta(seconds=10)), [])
        events = pa.monitor_exits(self.db, now=CLOCK)
        self.assertIn((row["id"], "signal_reversal", "submitted"), events)
        pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=5))
        self.assertEqual(self.sells(), [{"quantity": 10, "status": "pending"}])

    def test_scalp_profile_without_signal_reversal_never_sells_on_crossover(self):
        base = CLOCK.replace(second=0) - timedelta(minutes=4)
        profile = exits.default_profile("scalp")
        self.assertFalse(profile.signal_reversal)
        run_id, row = self.managed(profile, opened=base, qty=10, horizon="scalp", interval="1m")
        job = self.crossover(run_id, "down")
        self.assertEqual(job["status"], "no_order", job)
        with transaction(self.db) as c:
            pa._store_signal(c, run_id, "AAPL", {"candle": ENTRY_CANDLE_AFTER, "signal": -1, "regime": "trend"})
        trade(self.db, "AAPL", 100.5, CLOCK - timedelta(seconds=20))
        self.assertEqual(pa.monitor_exits(self.db, now=CLOCK - timedelta(seconds=10)), [])
        self.assertEqual(self.sells(), [])
        self.assertEqual((self.pos()["status"], self.pos()["quantity"], self.shares()), ("open", 10, 10))

    def test_pending_profile_entry_is_not_sold_by_crossover(self):
        run_id, _ = self.managed(exits.default_profile("intraday"), opened=CLOCK, qty=10,
                                 horizon="intraday", interval="15m")
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET status='pending', opened_at=NULL")
        self.assertEqual(self.crossover(run_id, "down")["status"], "no_order")
        self.assertEqual(self.sells(), [])

    def test_fixed_plan_exit_pending_blocks_a_second_sell(self):
        """Idempotency: the stop already routed a SELL; the crossover must not route another one."""
        self.hold_shares(5)
        run_id, row = self.position(opened=CLOCK - timedelta(minutes=4))          # stop 98
        trade(self.db, "AAPL", 97.5, CLOCK - timedelta(seconds=20))
        events = pa.monitor_exits(self.db, now=CLOCK - timedelta(seconds=10))
        self.assertIn((row["id"], "stop_loss", "submitted"), events)
        job = self.crossover(run_id, "down")
        self.assertEqual(job["status"], "no_order", job)
        self.assertIn("pending", job["reason"])
        self.assertEqual(self.sells(), [{"quantity": 5, "status": "pending"}])

    def test_fixed_plan_crossover_sell_claims_the_position(self):
        """The crossover SELL becomes the position's exit order, so a stop cannot route a second SELL."""
        self.hold_shares(5)
        run_id, row = self.position(opened=CLOCK - timedelta(minutes=4), quantity=5)
        job = self.crossover(run_id, "down")
        self.assertEqual(job["status"], "pending", job)
        pos = self.pos()
        self.assertEqual((pos["status"], pos["exit_reason"], pos["exit_order"]), ("exiting", "signal_reversal",
                                                                                   job["order_id"]))
        trade(self.db, "AAPL", 97.5, CLOCK - timedelta(seconds=20))               # would trigger the stop
        pa.monitor_exits(self.db, now=CLOCK - timedelta(seconds=10))
        self.assertEqual(self.sells(), [{"quantity": 5, "status": "pending"}])
        self.fill(97.4, CLOCK + timedelta(seconds=1))
        events = pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=2))
        self.assertIn((row["id"], "closed"), events)
        self.assertEqual((self.pos()["status"], self.shares()), ("closed", 0))

    def test_fixed_plan_crossover_sells_only_the_managed_quantity(self):
        self.hold_shares(8)
        run_id, _ = self.position(opened=CLOCK - timedelta(minutes=4), quantity=5)
        self.crossover(run_id, "down")
        self.assertEqual(self.sells(), [{"quantity": 5, "status": "pending"}])

    def test_bearish_crossover_cannot_sell_40_manual_shares(self):
        state = self.start(mode="sma")
        self.hold_shares(40)
        job = self.crossover(state["run"]["id"], "down")
        self.assertEqual(job["status"], "no_order", job)
        self.assertEqual(self.sells(), [])
        self.assertEqual(self.shares(), 40)

    def test_pending_sells_reserve_part_of_the_assigned_quantity(self):
        self.hold_shares(40)
        run_id, _ = self.position(opened=CLOCK - timedelta(minutes=4), quantity=5)
        with transaction(self.db) as c:
            paper_order = pa.submit_order(c, "live", "AAPL", "sell", "manual-sell", 2, None)
            self.assertEqual(paper_order["status"], "pending")
            self.assertEqual(pa._exit_quantity(c, run_id, "AAPL", 40), 3)


class OvernightRefusalTests(LiveCase):
    """HIGH 5: refuse overnight holds before any order is submitted."""

    def test_start_refuses_swing_and_flatten_none_without_flag(self):
        with self.assertRaises(ValueError) as caught:
            self.start(mode="sma", horizon="swing", interval="1d")
        self.assertIn("INVEST_ALLOW_OVERNIGHT=1", str(caught.exception))
        flat_none = custom(horizon="scalp", flatten="none").to_dict()
        with self.assertRaises(ValueError):
            self.start(mode="sma", interval="1m", exit_profile=flat_none)
        self.assertEqual(self.rows("SELECT count(*) AS n FROM paper_automation_runs")[0]["n"], 0)
        with patch.dict(os.environ, {"INVEST_ALLOW_OVERNIGHT": "1"}):
            self.assertEqual(self.start(mode="sma", horizon="swing", interval="1d")["horizon"], "swing")
            self.assertEqual(self.start(mode="sma", interval="1m", exit_profile=flat_none)["horizon"], "scalp")
        # Session-flattening horizons are unaffected.
        self.assertEqual(self.start(mode="sma", horizon="intraday", interval="15m")["horizon"], "intraday")

    def option_run(self):
        with patch.dict(os.environ, {"INVEST_ALLOW_OVERNIGHT": "1"}):
            state = self.start(mode="openai", options=True, horizon="swing", interval="1d")
        return state["run"]["id"]

    def saved_buy(self, run_id, facts_extra):
        candle = "2026-12-14T14:30:00Z"
        job_id = self.job(run_id, status="analyzing", snapshot_id="snap-1", interval="1d", candle=candle)
        decision = {"snapshot_id": "snap-1", "status": "valid", "reviewer": {"answers": {"verdict": "accept"}},
                    "explanation": "ok", "capture": None, "visual_comparison": None, "proposal": "buy",
                    "eligible_for_paper_order": True, "quantity": 1,
                    "facts": {"account": {"book": "live"}, "symbol": "AAPL", "interval": "1d",
                              "candle_timestamp": candle, "market_data": "observed", **facts_extra}}
        with transaction(self.db) as c:
            c.execute("INSERT INTO decisions VALUES (?, ?)", ("dec-1", json.dumps(decision)))
        return job_id

    def test_routed_option_entry_refused_before_route(self):
        run_id = self.option_run()                        # started with the flag, which is now off
        job_id = self.saved_buy(run_id, {"option_plan": {"action": "buy", "code": "AAPL261218C00100000"}})
        with patch.object(pa.option_strategy, "route") as route:
            pa.apply_saved_decision(self.db, run_id, job_id, "dec-1")
        route.assert_not_called()
        job = self.rows("SELECT status, reason, order_id FROM paper_automation_jobs WHERE id=?", job_id)[0]
        self.assertEqual(job["status"], "no_order", job)
        self.assertIn("INVEST_ALLOW_OVERNIGHT=1", job["reason"])
        self.assertIsNone(job["order_id"])
        self.assertEqual(self.rows("SELECT count(*) AS n FROM automation_positions")[0]["n"], 0)

    def test_routed_entry_proceeds_when_overnight_allowed(self):
        run_id = self.option_run()
        job_id = self.saved_buy(run_id, {"option_plan": {"action": "buy", "code": "AAPL261218C00100000"}})
        with patch.dict(os.environ, {"INVEST_ALLOW_OVERNIGHT": "1"}), \
                patch.object(pa.option_strategy, "route") as route, \
                patch.object(pa, "_record_routed_entry"):
            pa.apply_saved_decision(self.db, run_id, job_id, "dec-1")
        route.assert_called_once()

    def test_local_stock_entry_refused_without_an_order(self):
        with patch.dict(os.environ, {"INVEST_ALLOW_OVERNIGHT": "1"}):
            run_id = self.start(mode="openai", horizon="swing", interval="1d")["run"]["id"]
        job_id = self.saved_buy(run_id, {"close": 100.0})
        pa.apply_saved_decision(self.db, run_id, job_id, "dec-1")
        self.assertEqual(self.rows("SELECT count(*) AS n FROM paper_orders")[0]["n"], 0)
        job = self.rows("SELECT status, reason FROM paper_automation_jobs WHERE id=?", job_id)[0]
        self.assertEqual(job["status"], "no_order")
        self.assertIn("INVEST_ALLOW_OVERNIGHT=1", job["reason"])

    def test_indicator_entry_refused_without_an_order(self):
        with patch.dict(os.environ, {"INVEST_ALLOW_OVERNIGHT": "1"}):
            run_id = self.start(mode="sma", horizon="swing", interval="1d")["run"]["id"]
        job = self.crossover(run_id, "up", shares=0)
        self.assertEqual(job["status"], "no_order")
        self.assertIn("INVEST_ALLOW_OVERNIGHT=1", job["reason"])
        self.assertEqual(self.rows("SELECT count(*) AS n FROM paper_orders")[0]["n"], 0)


class ZeroDteFlattenTests(LiveCase):
    """MEDIUM 9: the 15:30 ET zero-DTE flatten fires on time alone."""

    AT_1530 = datetime(2026, 12, 15, 20, 30, tzinfo=UTC)         # 15:30 ET

    def test_zero_dte_profile_flattens_at_1530_without_trades(self):
        opened = self.AT_1530 - timedelta(minutes=30)
        _, row = self.managed(custom(flatten="zero_dte"), opened=opened)
        self.assertEqual(pa.monitor_exits(self.db, now=self.AT_1530 - timedelta(seconds=1)), [])
        events = pa.monitor_exits(self.db, now=self.AT_1530)
        self.assertIn((row["id"], "zero_dte_flatten", "submitted"), events)
        self.assertEqual(self.sells(), [{"quantity": 10, "status": "pending"}])

    def test_session_close_profile_waits_for_1555(self):
        opened = self.AT_1530 - timedelta(minutes=30)
        self.managed(custom(), opened=opened)
        self.assertEqual(pa.monitor_exits(self.db, now=self.AT_1530 + timedelta(minutes=10)), [])


class SweepStrategyNameTests(LiveCase):
    """HIGH 4a: sweep strategy names start live runs; params are applied or rejected, never ignored."""

    def test_ma_cross_aliases_and_params_set_the_windows(self):
        self.assertEqual(pa.resolve_strategy("ema_cross"), "ema")
        self.assertEqual(pa.resolve_strategy("SMA_CROSS"), "sma")
        state = self.start(strategy="ema_cross", interval="5m", short=2, long=3,
                           params={"ema_cross": {"short": 20, "long": 50}})
        run = self.rows("SELECT strategy, short_window, long_window FROM paper_automation_runs")[0]
        self.assertEqual((run["short_window"], run["long_window"]), (20, 50))
        self.assertEqual(run["strategy"], "ema-crossover-v1")
        self.assertEqual(self.rows("SELECT mode FROM run_symbols")[0]["mode"], "ema")
        self.assertEqual(self.rows("SELECT strategy FROM automation_run_settings")[0]["strategy"], "ema")
        self.assertTrue(state["run"]["id"])
        self.start(strategy="sma_cross", params={"sma_cross": {"short": 10, "long": 30}})
        run = self.rows("SELECT short_window, long_window FROM paper_automation_runs ORDER BY rowid DESC")[0]
        self.assertEqual((run["short_window"], run["long_window"]), (10, 30))

    def test_bad_params_are_rejected_and_all_sweep_params_are_supported(self):
        bad = [
            dict(strategy="ema_cross", params={"sma_cross": {"short": 10, "long": 30}}),     # wrong family
            dict(strategy="ema_cross", params={"ema_cross": {"short": 50, "long": 20}}),     # short >= long
            dict(strategy="ema_cross", params={"ema_cross": {"short": 9, "fast": 3}}),       # unknown key
            dict(strategy="vwap", params={"vwap": {"deadband": 0.1}}),                       # out of range
            dict(strategy="adx", params={"adx": {"threshold": True}}),                       # bool is not numeric
            dict(strategy="rsi", params={"rsi": {"bullish": 40, "bearish": 60}}),           # inverted
            dict(strategy="ema_cross", params=["short", 9]),
        ]
        for settings in bad:
            with self.subTest(settings=settings), self.assertRaises(ValidationError):
                pa.AutomationStart(symbol="AAPL", **settings)
        supported = {
            "vwap": {"vwap": {"deadband": 0.001}},
            "adx": {"adx": {"threshold": 28}},
            "rsi": {"rsi": {"period": 7, "bullish": 60, "bearish": 40}},
            "macd": {"macd": {"fast": 8, "slow": 21, "signal": 5}},
            "orb": {"orb": {"opening_bars": 30}},
            "RSI+EMA+VWAP": {},
        }
        for name, params in supported.items():
            with self.subTest(name=name):
                self.assertIsNotNone(pa.AutomationStart(symbol="AAPL", strategy=name, params=params))

    def test_unknown_strategy_names_the_runnable_ones(self):
        with self.assertRaises(ValidationError) as caught:
            pa.AutomationStart(symbol="AAPL", strategy="bollinger")
        text = str(caught.exception)
        for name in ("ema_cross", "sma_cross", "vwap", "orb", "adx", "RSI+EMA+VWAP"):
            self.assertIn(name, text)

    def test_every_sweep_family_resolves_and_agrees_with_the_gate_lookup(self):
        families = set(sweep.FAMILIES) | {f for fams in sweep.HORIZON_FAMILIES.values() for f in fams}
        for family in sorted(families):
            with self.subTest(family=family):
                live = pa.resolve_strategy(family)
                self.assertEqual(recommend.strategy_key(live), recommend.strategy_key(family))
                self.assertEqual(recommend.strategy_key(live), family)

    def test_single_signal_strategies_evaluate_through_the_registry(self):
        bars = [{"timestamp": f"2026-12-15T{14 + (i + 30) // 60:02d}:{(i + 30) % 60:02d}:00Z",
                 "open": 100 + i * 0.5, "high": 100.4 + i * 0.5, "low": 99.8 + i * 0.5, "close": 100.3 + i * 0.5,
                 "volume": 1000} for i in range(40)]
        for name in ("vwap", "orb", "adx"):
            with self.subTest(name=name):
                self.assertTrue(pa.is_combined(pa.resolve_strategy(name)))
                result = indicators.evaluate_strategy(pa.strategy_spec(name), bars)
                self.assertEqual(result["strategy"], name)
                self.assertEqual(list(result["votes"]), [name])
                self.assertTrue(result["ready"], result["reasons"])
                self.assertEqual(result["signal"], 1, result["reasons"])
        self.assertEqual(pa.strategy_spec("RSI+EMA+VWAP"), "RSI+EMA+VWAP")

    def test_adx_run_claims_a_candle_end_to_end(self):
        now = CLOCK.replace(second=0, microsecond=0)
        start = now - timedelta(minutes=40)
        for minute in range(40):
            at = start + timedelta(minutes=minute, seconds=5)
            trade(self.db, "AAPL", 100 + 0.5 * minute, at)
            trade(self.db, "AAPL", 100.3 + 0.5 * minute, at + timedelta(seconds=20))
        trade(self.db, "AAPL", 119.8, CLOCK - timedelta(seconds=1))          # fresh L1 quote for the entry gate
        run_id = self.start(strategy="adx")["run"]["id"]
        with transaction(self.db) as c:
            c.execute("UPDATE paper_automation_runs SET started_at=? WHERE id=?", (start.isoformat(), run_id))
        result = pa.claim_candle(self.db, run_id, SnapshotRequest(symbol="AAPL", timestamp=now - timedelta(minutes=3)),
                                 "Webull")
        self.assertEqual(result["status"], "pending", result)
        self.assertIn("adx signalled up", result["reason"])
        signal = pa.automation_state(self.db, run_id)["symbols"][0]["signal"]
        self.assertEqual((signal["strategy"], signal["signal"]), ("adx", 1))

    def test_gate_acknowledgement_finds_the_scorecard_for_an_alias(self):
        from backend.tests.test_recommend import make_card, sweep_result
        recommend.save_sweep(self.db, sweep_result([make_card("AAPL", "ema_cross", "15m", win=14.0)]))
        with self.assertRaises(ValueError) as caught:
            self.start(strategy="ema_cross", horizon="intraday", interval="15m")
        self.assertIn("did not pass the strategy gate", str(caught.exception))
        self.assertTrue(self.start(strategy="ema_cross", horizon="intraday", interval="15m",
                                   gate_acknowledged=True)["run"]["id"])
