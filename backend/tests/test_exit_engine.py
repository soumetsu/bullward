"""Wave 7 live paper exit engine with per-horizon exit profiles: schema v6, run horizon settings, profile-built
entries, scale-out partial exits with exact quantity bookkeeping, break-even, signal/regime/event exits, max hold,
session flatten and the overnight-carry refusal. Fake clock, recorded trades only, no network, no model calls."""
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pydantic import ValidationError

from backend import database, exits, paper_automation as pa, risk
from backend.database import migrate_database
from backend.paper import process_live_account, transaction
from backend.tests.test_wave2_automation import CLOCK, Case, asgi, main, trade


def profile_state(profile, *, entry=100.0, qty=10, atr=1.0, interval="1m", entry_candle="2026-12-15T14:00:00Z"):
    profile = exits.ExitProfile.from_dict(profile)
    state = exits.open_state(profile, "long", entry, qty, atr)
    return {"horizon": profile.horizon, "profile": profile.to_dict(), "state": state.to_dict(), "atr": atr,
            "interval": interval, "entry_candle": entry_candle, "cost_allowance": 0.02, "pending": None}


def custom(**changes):
    base = dict(horizon="intraday", stop_atr=2.0, target_atr=None, trail_atr=None, breakeven_after_r=None,
                scale_out=(), signal_reversal=False, regime_exit=False, max_hold_bars=None,
                flatten="session_close", event_exit="none")
    base.update(changes)
    return exits.ExitProfile(**base)


class ProfileCase(Case):
    def setUp(self):
        super().setUp()
        self.env_extra = patch.dict(os.environ, {"INVEST_ALLOW_OVERNIGHT": "", exits.EVENT_CALENDAR_ENV: ""})
        self.env_extra.start()
        pa._calendar_cache.clear()

    def tearDown(self):
        self.env_extra.stop()
        super().tearDown()

    def managed(self, profile, *, opened, qty=10, entry=100.0, atr=1.0, interval="1m", **start):
        state = self.start(mode="sma", **start)
        run_id = state["run"]["id"]
        data = profile_state(profile, entry=entry, qty=qty, atr=atr, interval=interval)
        plan = risk.build_exit_plan(entry, stop_distance=data["state"]["initial_risk_per_unit"])
        with transaction(self.db) as c:
            run = pa._run(c, run_id)
            pa._insert_position(c, run, {"id": None, "symbol": "AAPL"}, code="AAPL", instrument="stock",
                                venue="local", quantity=qty, entry_price=entry, plan=plan, sizing={},
                                gates={"ok": True, "reasons": []}, opened_at=opened.isoformat(), exit_state=data)
            c.execute("UPDATE paper_accounts SET shares=?, cost_basis=? WHERE id='live'", (qty, str(entry * qty)))
        return run_id, self.rows("SELECT * FROM automation_positions WHERE run=?", run_id)[0]

    def fill(self, price, at):
        trade(self.db, "AAPL", price, at)
        process_live_account(self.db)

    def shares(self):
        return self.rows("SELECT shares FROM paper_accounts WHERE id='live'")[0]["shares"]

    def sells(self):
        return self.rows("SELECT quantity, status FROM paper_orders WHERE side='sell' ORDER BY id")

    def pos(self):
        row = self.rows("SELECT * FROM automation_positions")[0]
        row["exit_state"] = json.loads(row["exit_state"]) if row["exit_state"] else None
        return row


class MigrationTests(unittest.TestCase):
    def test_v5_database_upgrades_to_v6_and_keeps_rows(self):
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            path = Path(folder) / "v5.sqlite3"
            with patch.object(database, "SCHEMA_VERSION", 5):
                migrate_database(path)
            with closing(sqlite3.connect(path)) as c, c:
                self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], 5)
                self.assertNotIn("horizon", {r[1] for r in c.execute("PRAGMA table_info(automation_run_settings)")})
                c.execute("""INSERT INTO paper_automation_runs (id, book, symbol, interval, strategy, short_window,
                             long_window, started_at, test_mode) VALUES ('r', 'live', 'AAPL', '1m', 's', 2, 3, 't', 0)""")
                c.execute("INSERT INTO automation_run_settings (run, strategy) VALUES ('r', 'sma')")
            migrate_database(path)
            migrate_database(path)     # idempotent
            with closing(sqlite3.connect(path)) as c, c:
                self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], database.SCHEMA_VERSION)
                self.assertEqual(c.execute("SELECT version FROM schema_metadata").fetchone()[0], database.SCHEMA_VERSION)
                settings = {r[1]: r for r in c.execute("PRAGMA table_info(automation_run_settings)")}
                for name in ("horizon", "exit_profile", "gate_acknowledged"):
                    self.assertIn(name, settings)
                    self.assertEqual(settings[name][3], 0)     # nullable
                self.assertIn("exit_state", {r[1] for r in c.execute("PRAGMA table_info(automation_positions)")})
                self.assertEqual(c.execute("SELECT strategy, horizon, exit_profile, gate_acknowledged FROM "
                                           "automation_run_settings").fetchone(), ("sma", None, None, None))
                with self.assertRaises(sqlite3.IntegrityError):
                    c.execute("UPDATE automation_run_settings SET exit_profile='not json'")
                with self.assertRaises(sqlite3.IntegrityError):
                    c.execute("UPDATE automation_run_settings SET horizon='weekly'")
                with self.assertRaises(sqlite3.IntegrityError):
                    c.execute("UPDATE automation_run_settings SET gate_acknowledged=2")


class RunHorizonSettingsTests(ProfileCase):
    def test_no_horizon_keeps_fixed_exits(self):
        state = self.start(mode="sma")
        self.assertIsNone(state["horizon"])
        self.assertIsNone(state["exit_profile"])
        self.assertIsNone(state["gate_acknowledged"])
        cfg = self.rows("SELECT horizon, exit_profile, gate_acknowledged FROM automation_run_settings")[0]
        self.assertEqual(cfg, {"horizon": None, "exit_profile": None, "gate_acknowledged": None})

    def test_horizon_stores_default_profile_and_acknowledgement(self):
        state = self.start(mode="sma", horizon="intraday", interval="15m", gate_acknowledged=True)
        self.assertEqual(state["horizon"], "intraday")
        self.assertEqual(exits.ExitProfile.from_dict(state["exit_profile"]), exits.default_profile("intraday"))
        self.assertIs(state["gate_acknowledged"], True)
        stored = self.rows("SELECT * FROM automation_run_settings")[0]
        self.assertEqual((stored["horizon"], stored["gate_acknowledged"]), ("intraday", 1))

    def test_custom_profile_sets_horizon_and_is_validated(self):
        chosen = exits.profile_grid("scalp")[3]
        state = self.start(mode="sma", interval="5m", exit_profile=chosen.to_dict())
        self.assertEqual(state["horizon"], "scalp")
        self.assertEqual(exits.ExitProfile.from_dict(state["exit_profile"]), chosen)
        with self.assertRaises(ValidationError):
            pa.AutomationStart(symbol="AAPL", horizon="swing", exit_profile=chosen.to_dict())
        with self.assertRaises(ValidationError):
            pa.AutomationStart(symbol="AAPL", exit_profile=dict(chosen.to_dict(), stop_atr=-1))
        with self.assertRaises(ValidationError):
            pa.AutomationStart(symbol="AAPL", horizon="weekly")

    def test_interval_must_match_horizon(self):
        for horizon, interval in (("scalp", "15m"), ("intraday", "1m"), ("swing", "1h")):
            with self.subTest(horizon=horizon), self.assertRaises(ValueError):
                self.start(mode="sma", horizon=horizon, interval=interval)

    def test_http_start_accepts_horizon_and_gate_acknowledged(self):
        feed = patch.object(main.app.state, "feed", type("Feed", (), {"db_path": self.db})(), create=True)
        with feed:
            status, body = asgi("POST", "/api/paper/automation/start", {
                "symbol": "AAPL", "book": "live", "mode": "sma", "interval": "5m", "horizon": "scalp", "legacy_mode": True,
                "gate_acknowledged": False})
            self.assertEqual(status, 201, body)
            self.assertEqual(body["horizon"], "scalp")
            self.assertIs(body["gate_acknowledged"], False)
            status, body = asgi("POST", "/api/paper/automation/start", {
                "symbol": "AAPL", "book": "live", "mode": "sma", "interval": "1m", "horizon": "swing"})
            self.assertEqual(status, 409, body)


class ProfileEntryTests(ProfileCase):
    def snapshot(self, close=100.0, atr_range=1.0):
        candles = [{"timestamp": f"2026-12-15T15:{i:02d}:00Z", "open": close, "high": close + atr_range / 2,
                    "low": close - atr_range / 2, "close": close} for i in range(20)]
        return {"candles": candles, "facts": {"close": close, "candle_timestamp": candles[-1]["timestamp"],
                                              "symbol": "AAPL", "interval": "15m",
                                              "account": {"cash": "100000", "value": "100000", "shares": 0}}}

    def cfg(self, horizon):
        return {"risk_overrides": {}, "exit_profile": exits.default_profile(horizon).to_dict() if horizon else None,
                "horizon": horizon}

    def test_profile_stop_sizes_the_entry_and_builds_exit_state(self):
        qty, entry = pa._stock_entry(self.snapshot(), self.cfg("intraday"), "balanced")
        profile = exits.default_profile("intraday")
        atr = entry["sizing"]["atr"]
        self.assertAlmostEqual(atr, 1.0)
        distance = risk.atr_stop_distance(atr, profile.stop_atr)
        self.assertAlmostEqual(entry["sizing"]["stop_distance"], distance)
        self.assertAlmostEqual(entry["plan"].stop_loss, 100 - distance)
        self.assertAlmostEqual(entry["plan"].trail_distance, risk.atr_stop_distance(atr, profile.trail_atr))
        state = entry["exit_state"]
        self.assertEqual((state["horizon"], state["interval"], state["pending"]), ("intraday", "15m", None))
        self.assertEqual(exits.ExitProfile.from_dict(state["profile"]), profile)
        self.assertEqual(state["state"]["quantity"], qty)
        self.assertAlmostEqual(state["state"]["stop"], 100 - distance)
        self.assertAlmostEqual(state["state"]["initial_risk_per_unit"], distance)
        # floor((100000 * 1%) / (1.5 + slippage)) shares, capped by the 25% position limit.
        self.assertEqual(qty, entry["sizing"]["quantity"])

    def test_scalp_profile_target_and_no_profile_regression(self):
        _, scalp = pa._stock_entry(self.snapshot(), self.cfg("scalp"), "balanced")
        self.assertAlmostEqual(scalp["plan"].take_profit, 101.5)
        self.assertAlmostEqual(scalp["exit_state"]["state"]["target"], 101.5)
        qty, plain = pa._stock_entry(self.snapshot(), {"risk_overrides": {}}, "balanced")
        self.assertNotIn("exit_state", plain)
        o = pa.effective_risk({}, "balanced")
        self.assertAlmostEqual(plain["plan"].stop_loss, 100 - risk.atr_stop_distance(1.0, o["stock_stop_atr_mult"]))

    def test_swing_entry_refused_without_overnight_flag(self):
        qty, reason = pa._stock_entry(self.snapshot(), self.cfg("swing"), "balanced")
        self.assertEqual(qty, 0)
        self.assertIn("INVEST_ALLOW_OVERNIGHT=1", reason)
        with patch.dict(os.environ, {"INVEST_ALLOW_OVERNIGHT": "1"}):
            qty, entry = pa._stock_entry(self.snapshot(), self.cfg("swing"), "balanced")
        self.assertGreater(qty, 0)
        self.assertEqual(entry["exit_state"]["horizon"], "swing")

    def test_activation_rebases_exit_state_to_fill(self):
        data = profile_state(custom(target_atr=3.0), entry=100.0, qty=4, atr=1.0)
        moved = pa._rebase_state(data, "101.5")
        self.assertEqual(moved["state"]["entry_price"], 101.5)
        self.assertAlmostEqual(moved["state"]["stop"], 99.5)
        self.assertAlmostEqual(moved["state"]["target"], 104.5)
        self.assertAlmostEqual(moved["state"]["initial_risk_per_unit"], 2.0)
        self.assertEqual(pa._requantify(data, 3)["state"]["remaining_quantity"], 3.0)


class ScaleOutEngineTests(ProfileCase):
    def test_partial_exit_then_stop_sells_exactly_the_position(self):
        base = CLOCK.replace(second=0) - timedelta(minutes=8)
        run_id, row = self.managed(custom(scale_out=((1.0, 0.3),)), opened=base, qty=10)   # level 102, stop 98
        trade(self.db, "AAPL", 101.0, base + timedelta(minutes=1, seconds=5))
        trade(self.db, "AAPL", 102.2, base + timedelta(minutes=1, seconds=30))
        events = pa.monitor_exits(self.db, now=base + timedelta(minutes=2, seconds=1))
        self.assertIn((row["id"], "scale_out", "submitted"), events)
        self.assertEqual(self.sells(), [{"quantity": 3, "status": "pending"}])
        pos = self.pos()
        self.assertEqual((pos["status"], pos["exit_state"]["pending"]), ("exiting", {"quantity": 3, "levels": 1}))
        # No double sell while the partial is pending.
        pa.monitor_exits(self.db, now=base + timedelta(minutes=2, seconds=5))
        self.assertEqual(len(self.sells()), 1)
        # Paper fills match trades after the submission clock (CLOCK).
        self.fill(102.1, CLOCK + timedelta(seconds=1))
        events = pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=2))
        self.assertIn((row["id"], "partial"), events)
        pos = self.pos()
        self.assertEqual((pos["status"], pos["quantity"], self.shares()), ("open", 7, 7))
        self.assertEqual(pos["exit_state"]["state"]["scaled_levels_done"], 1)
        self.assertEqual(pos["exit_state"]["state"]["remaining_quantity"], 7)
        self.assertIsNone(pos["exit_state"]["pending"])
        self.assertIsNone(pos["exit_at"])
        # A later stop closes only the remaining 7 shares.
        trade(self.db, "AAPL", 97.5, CLOCK + timedelta(seconds=30))
        events = pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=40))
        self.assertIn((row["id"], "stop_loss", "submitted"), events)
        self.assertEqual([s["quantity"] for s in self.sells()], [3, 7])
        self.fill(97.4, CLOCK + timedelta(seconds=50))
        events = pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=55))
        self.assertIn((row["id"], "closed"), events)
        self.assertEqual(self.shares(), 0)
        fills = self.rows("SELECT o.quantity FROM paper_orders o JOIN paper_fills f ON f.order_id=o.id "
                          "WHERE o.side='sell'")
        self.assertEqual(sum(f["quantity"] for f in fills), 10)
        state = pa.automation_state(self.db, run_id)
        self.assertEqual(state["exits"][0]["exit_reason"], "stop_loss")

    def test_unmanaged_shares_are_never_sold_or_adopted(self):
        base = CLOCK.replace(second=0) - timedelta(minutes=4)
        _, row = self.managed(custom(scale_out=((1.0, 0.3),)), opened=base, qty=10)
        with transaction(self.db) as c:
            c.execute("UPDATE paper_accounts SET shares=15 WHERE id='live'")    # 5 shares bought by hand
        trade(self.db, "AAPL", 102.2, base + timedelta(minutes=1, seconds=30))
        pa.monitor_exits(self.db, now=base + timedelta(minutes=2, seconds=1))
        self.fill(102.1, CLOCK + timedelta(seconds=1))
        pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=2))
        pos = self.pos()
        self.assertEqual((pos["status"], pos["quantity"], self.shares()), ("open", 7, 12))
        trade(self.db, "AAPL", 97.5, CLOCK + timedelta(seconds=30))
        pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=40))
        self.assertEqual([s["quantity"] for s in self.sells()], [3, 7])
        self.fill(97.4, CLOCK + timedelta(seconds=50))
        events = pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=55))
        self.assertIn((row["id"], "closed"), events)
        self.assertEqual((self.pos()["status"], self.shares()), ("closed", 5))

    def test_rejected_partial_clears_pending_and_keeps_quantity(self):
        base = CLOCK.replace(second=0) - timedelta(minutes=4)
        _, row = self.managed(custom(scale_out=((1.0, 0.5),)), opened=base, qty=10)
        trade(self.db, "AAPL", 102.5, base + timedelta(minutes=1, seconds=20))
        pa.monitor_exits(self.db, now=base + timedelta(minutes=2, seconds=1))
        with transaction(self.db) as c:
            c.execute("UPDATE paper_orders SET status='rejected', reason='Venue closed.' WHERE side='sell'")
        events = pa.monitor_exits(self.db, now=base + timedelta(minutes=2, seconds=3))
        self.assertIn((row["id"], "failed"), events)
        pos = self.pos()
        self.assertEqual((pos["status"], pos["quantity"]), ("open", 10))
        self.assertIsNone(pos["exit_state"]["pending"])
        self.assertEqual(pos["exit_state"]["state"]["scaled_levels_done"], 0)

    def test_quantity_too_small_for_a_level_books_it_without_an_order(self):
        base = CLOCK.replace(second=0) - timedelta(minutes=4)
        _, row = self.managed(custom(scale_out=((1.0, 0.25),)), opened=base, qty=2)
        trade(self.db, "AAPL", 102.5, base + timedelta(minutes=1, seconds=20))
        self.assertEqual(pa.monitor_exits(self.db, now=base + timedelta(minutes=2, seconds=1)), [])
        self.assertEqual(self.sells(), [])
        pos = self.pos()
        self.assertEqual((pos["status"], pos["quantity"]), ("open", 2))
        self.assertEqual(pos["exit_state"]["state"]["scaled_levels_done"], 1)


class ProfileExitEngineTests(ProfileCase):
    def test_break_even_moves_stop_then_exits_with_reason(self):
        base = CLOCK.replace(second=0) - timedelta(minutes=8)
        _, row = self.managed(custom(breakeven_after_r=1.0), opened=base)
        trade(self.db, "AAPL", 102.1, base + timedelta(minutes=1, seconds=10))
        trade(self.db, "AAPL", 101.0, base + timedelta(minutes=1, seconds=50))
        self.assertEqual(pa.monitor_exits(self.db, now=base + timedelta(minutes=2, seconds=1)), [])
        state = self.pos()["exit_state"]["state"]
        self.assertTrue(state["breakeven_done"])
        self.assertAlmostEqual(state["stop"], 100.02)
        self.assertEqual(state["bars_held"], 1)
        trade(self.db, "AAPL", 100.0, base + timedelta(minutes=2, seconds=30))
        events = pa.monitor_exits(self.db, now=base + timedelta(minutes=3, seconds=1))
        self.assertIn((row["id"], "break_even_stop", "submitted"), events)
        self.assertEqual(self.sells(), [{"quantity": 10, "status": "pending"}])

    def test_gap_through_stop_on_a_bar_exits(self):
        base = CLOCK.replace(second=0) - timedelta(minutes=6)
        _, row = self.managed(custom(), opened=base)          # stop 98
        trade(self.db, "AAPL", 96.0, base + timedelta(minutes=1, seconds=2))
        trade(self.db, "AAPL", 99.0, base + timedelta(minutes=1, seconds=40))
        events = pa.monitor_exits(self.db, now=base + timedelta(minutes=2, seconds=1))
        self.assertIn((row["id"], "stop_loss", "submitted"), events)
        self.assertIn("at 96.0", self.pos()["note"])          # filled at the gapped open, not at 98

    def test_signal_reversal_after_entry(self):
        base = CLOCK.replace(second=0) - timedelta(minutes=4)
        run_id, row = self.managed(custom(signal_reversal=True), opened=base)
        record = {"candle": "2026-12-15T14:00:00Z", "signal": -1, "regime": "trend"}
        with transaction(self.db) as c:
            pa._store_signal(c, run_id, "AAPL", record)        # not after the entry candle: ignored
        trade(self.db, "AAPL", 100.5, CLOCK - timedelta(seconds=20))
        self.assertEqual(pa.monitor_exits(self.db, now=CLOCK - timedelta(seconds=10)), [])
        with transaction(self.db) as c:
            pa._store_signal(c, run_id, "AAPL", dict(record, candle="2026-12-15T15:55:00Z"))
        events = pa.monitor_exits(self.db, now=CLOCK - timedelta(seconds=5))
        self.assertIn((row["id"], "signal_reversal", "submitted"), events)

    def test_regime_exit_on_range_regime(self):
        base = CLOCK.replace(second=0) - timedelta(minutes=4)
        run_id, row = self.managed(custom(regime_exit=True), opened=base)
        with transaction(self.db) as c:
            pa._store_signal(c, run_id, "AAPL", {"candle": "2026-12-15T15:55:00Z", "signal": 1, "exit_regime": "range"})
        trade(self.db, "AAPL", 100.5, CLOCK - timedelta(seconds=20))
        events = pa.monitor_exits(self.db, now=CLOCK - timedelta(seconds=10))
        self.assertIn((row["id"], "regime_exit", "submitted"), events)

    def test_event_calendar_flattens_and_tightens(self):
        base = CLOCK.replace(second=0) - timedelta(minutes=4)
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            path = Path(folder) / "events.json"
            path.write_text(json.dumps([{"start": (CLOCK - timedelta(minutes=1)).isoformat(),
                                         "end": (CLOCK + timedelta(minutes=30)).isoformat(), "kind": "scheduled",
                                         "symbol": "*", "label": "CPI"}]))
            with patch.dict(os.environ, {exits.EVENT_CALENDAR_ENV: str(path)}):
                _, row = self.managed(custom(event_exit="flatten"), opened=base)
                # No fresh trade: the event flatten still fires on time alone.
                self.assertEqual(pa.monitor_exits(self.db, now=CLOCK - timedelta(minutes=2)), [])
                events = pa.monitor_exits(self.db, now=CLOCK)
        self.assertIn((row["id"], "event_flatten", "submitted"), events)

    def test_event_tighten_moves_stop(self):
        base = CLOCK.replace(second=0) - timedelta(minutes=4)
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            path = Path(folder) / "events.json"
            path.write_text(json.dumps({"events": [{"start": base.isoformat(), "end": CLOCK.isoformat(),
                                                    "kind": "earnings", "symbol": "AAPL"}]}))
            with patch.dict(os.environ, {exits.EVENT_CALENDAR_ENV: str(path)}):
                self.managed(custom(event_exit="tighten"), opened=base)
                trade(self.db, "AAPL", 101.0, base + timedelta(minutes=1, seconds=30))
                self.assertEqual(pa.monitor_exits(self.db, now=base + timedelta(minutes=2, seconds=1)), [])
        state = self.pos()["exit_state"]["state"]
        self.assertEqual((state["stop"], state["stop_reason"]), (100.0, "event_tighten"))

    def test_max_hold_counts_run_interval_bars(self):
        base = CLOCK.replace(second=0) - timedelta(minutes=12)
        _, row = self.managed(custom(max_hold_bars=1), opened=base, interval="5m")   # 1 x 5m = 5 one-minute bars
        for minute in range(1, 5):
            trade(self.db, "AAPL", 100.2, base + timedelta(minutes=minute, seconds=10))
        self.assertEqual(pa.monitor_exits(self.db, now=base + timedelta(minutes=5, seconds=1)), [])
        self.assertEqual(self.pos()["exit_state"]["state"]["bars_held"], 4)
        trade(self.db, "AAPL", 100.3, base + timedelta(minutes=5, seconds=10))
        events = pa.monitor_exits(self.db, now=base + timedelta(minutes=6, seconds=1))
        self.assertIn((row["id"], "max_hold", "submitted"), events)


class SessionFlattenTests(ProfileCase):
    CLOSE = datetime(2026, 12, 15, 21, 0, tzinfo=UTC)          # 16:00 ET

    def test_session_flatten_at_1555_et_without_trades(self):
        opened = self.CLOSE - timedelta(minutes=30)
        _, row = self.managed(custom(), opened=opened)
        self.assertEqual(pa.monitor_exits(self.db, now=self.CLOSE - timedelta(minutes=5, seconds=1)), [])
        events = pa.monitor_exits(self.db, now=self.CLOSE - timedelta(minutes=5))
        self.assertIn((row["id"], "session_flatten", "submitted"), events)

    def test_swing_is_flattened_at_close_unless_overnight_allowed(self):
        opened = self.CLOSE - timedelta(minutes=30)
        _, row = self.managed(exits.default_profile("swing"), opened=opened, atr=1.0)
        with patch.dict(os.environ, {"INVEST_ALLOW_OVERNIGHT": "1"}):
            self.assertEqual(pa.monitor_exits(self.db, now=self.CLOSE - timedelta(minutes=2)), [])
        events = pa.monitor_exits(self.db, now=self.CLOSE - timedelta(minutes=2))
        self.assertIn((row["id"], "session_flatten", "submitted"), events)

    def test_position_carried_overnight_is_flattened_next_morning(self):
        opened = self.CLOSE - timedelta(minutes=30)
        _, row = self.managed(exits.default_profile("swing"), opened=opened, atr=1.0)
        morning = self.CLOSE + timedelta(hours=17, minutes=40)   # Wednesday 09:40 ET
        trade(self.db, "AAPL", 100.4, morning - timedelta(seconds=5))
        with patch.dict(os.environ, {"INVEST_ALLOW_OVERNIGHT": "1"}):
            self.assertNotIn("session_flatten", [e[1] for e in pa.monitor_exits(self.db, now=morning)])
        events = pa.monitor_exits(self.db, now=morning + timedelta(seconds=1))
        self.assertIn((row["id"], "session_flatten", "submitted"), events)

    def test_fixed_plan_position_is_not_session_flattened(self):
        """Regression: positions without a profile keep the Wave 2 exits (no new session flatten)."""
        opened = self.CLOSE - timedelta(minutes=30)
        self.hold_shares(5)
        _, row = self.position(opened=opened)
        self.assertIsNone(row["exit_state"])
        self.assertEqual(pa.monitor_exits(self.db, now=self.CLOSE - timedelta(minutes=1)), [])

    def test_public_position_reports_profile_state(self):
        _, row = self.managed(custom(breakeven_after_r=1.0), opened=CLOCK - timedelta(minutes=3))
        state = pa.automation_state(self.db, row["run"])
        [position] = state["positions"]
        self.assertEqual(position["exit_profile"]["horizon"], "intraday")
        self.assertEqual(position["active_stop"], 98.0)
        self.assertEqual(position["exit_profile"]["stop_reason"], "stop_loss")


if __name__ == "__main__":
    unittest.main()
