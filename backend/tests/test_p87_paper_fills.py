"""Prompt 87 A (H3): local paper stock fills charge the backtest's modeled spread and slippage."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from backend import costs, paper
from backend.backtest import _Costs, _fill
from backend.horizons import horizon_request
from backend.observations import initialize_database, record_observation
from backend import paper_automation as pa
from backend.tests import test_wave2_automation as wave2
from backend.tests.test_strategy_selection import ClaimBase


class LocalFillFrictionTests(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.db = Path(self.folder.name) / "paper.sqlite3"
        initialize_database(self.db)
        paper.initialize_paper(self.db)
        calibration = {"regular_hours_only": True, "measured_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                       "symbols": {"MSFT": {"half_spread_bps_p75": 1.4892, "samples": 58}}}
        path = Path(self.folder.name) / "spread_calibration.json"
        path.write_text(json.dumps(calibration))
        self.clock = clock = mock.Mock(wraps=datetime, **{"now.side_effect": lambda tz=None: self.at})
        self.at = datetime(2026, 12, 22, 16, 0, tzinfo=UTC)      # Tuesday 11:00 ET: market orders fill in regular hours
        for patcher in (mock.patch.object(costs, "CALIBRATION_PATH", path), mock.patch.object(paper, "datetime", clock)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def tick(self, price, key):
        self.at += timedelta(milliseconds=5)
        now = self.at
        record_observation(self.db, {"id": "MSFT", "time": int(now.timestamp() * 1000), "price": price,
                                     "kind": "stock_trade"}, now, source_event_id=key)

    def fill(self, action, price, key):
        paper.execute_action(self.db, "live", "MSFT", action, key, 2 if action == "buy" else None)
        self.tick(price, key)
        paper.process_live_account(self.db)
        with paper.transaction(self.db) as connection:
            return Decimal(connection.execute("SELECT price FROM paper_fills ORDER BY rowid DESC LIMIT 1").fetchone()[0])

    def test_round_trip_matches_the_backtest_fill_model(self):
        request = horizon_request("MSFT", "intraday", "15m", cost_mode="measured", exec_delay_ms=0)
        self.assertEqual(request.half_spread_bps, 1.4892)
        model = _Costs(request)
        for action, side in (("buy", "buy"), ("close", "sell")):
            expected = _fill(model, side, 400.0, 2, None)["price"]
            self.assertAlmostEqual(float(self.fill(action, 400.0, action)), expected, places=3)
        with paper.transaction(self.db) as connection:
            account = paper._account(connection, "live")
        # Flat price, so the whole loss is two half-spreads plus slippage: 2 x (1.4892 + 1.0) bp of $800.
        self.assertAlmostEqual(float(account["realized"]), -2 * 2.4892 / 10_000 * 800, places=2)


class FillTimeCapTests(ClaimBase):
    """AS-7: the cap and the entry cutoff are checked with the price and the policy the entry really gets."""

    def submitted(self):
        run_id = pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book="live", selection="auto",
                                                                 horizon_mode="auto", ai_review=False))["run"]["id"]
        with paper.transaction(self.db) as connection:
            connection.execute("UPDATE paper_automation_runs SET started_at=?", (self.start_at.isoformat(),))
            self.assertIsNone(pa._run_profile(pa._settings(connection, run_id)))     # the run itself has no exit profile
        self.set_active(run_id, ["ema"])
        self.states = {"ema_cross": 1}
        self.assertEqual(self.claim(run_id, 1)["status"], "pending")
        return run_id

    def fill(self, price, at=None):
        at = at or wave2.CLOCK + timedelta(seconds=5)
        wave2.trade(self.db, "AAPL", price, at)
        with mock.patch.object(wave2, "CLOCK", at):
            paper.process_live_account(self.db)
            pa.monitor_exits(self.db, now=at)
        order, = self.rows("SELECT status, reason FROM paper_orders")
        return order

    def assert_untouched(self):
        self.assertEqual(self.rows("SELECT * FROM paper_fills"), [])
        account, = self.rows("SELECT cash, shares FROM paper_accounts WHERE id='live'")
        self.assertEqual((Decimal(account["cash"]), account["shares"]), (Decimal(1_000), 0))
        self.assertEqual([row["status"] for row in self.rows("SELECT status FROM automation_positions")], ["cancelled"])
        with paper.transaction(self.db) as connection:
            self.assertIsNone(pa._book_entry_position(connection, "live", "AAPL"))

    def test_a_buy_that_crosses_the_cap_only_after_friction_is_rejected(self):
        for price, status in ((100.0, "rejected"), (99.0, "filled")):
            with self.subTest(price=price):
                if status == "filled":
                    self.tearDown()
                    self.setUp()
                self.submitted()
                with paper.transaction(self.db) as connection:       # 2 x $100.00 is exactly 20% of $1,000
                    connection.execute("UPDATE paper_orders SET quantity=2")
                    connection.execute("UPDATE automation_positions SET quantity=2")
                order = self.fill(price)
                self.assertEqual(order["status"], status, order["reason"])
                if status == "rejected":
                    self.assertIn("20%", order["reason"])
                    self.assert_untouched()

    def test_an_auto_horizon_order_past_its_cutoff_is_not_filled(self):
        self.submitted()
        late = datetime(2026, 12, 15, 20, 51, tzinfo=UTC)            # 15:51 ET: this position flattens at 15:55
        with paper.transaction(self.db) as connection:
            connection.execute("UPDATE paper_automation_jobs SET cutoff=?",
                               ((late - timedelta(minutes=2)).isoformat(timespec="microseconds"),))
        order = self.fill(104.0, late)
        self.assertEqual(order["status"], "rejected")
        self.assertIn("No new entries", order["reason"])
        self.assert_untouched()

    def test_live_sizing_leaves_room_for_the_friction(self):
        candles = [{"timestamp": f"2026-12-15T15:{i:02d}:00Z", "open": 100.0, "high": 100.05, "low": 99.95, "close": 100.0}
                   for i in range(30)]
        facts = {"close": 100.0, "candle_timestamp": candles[-1]["timestamp"], "interval": "1m", "symbol": "AAPL",
                 "account": {"cash": "10000", "value": "10000", "shares": 0}}
        cfg = pa._cap_live_position({"risk_overrides": {}, "max_position_pct": 0.2}, "balanced")
        sizing = pa._stock_sizing({"facts": facts, "candles": candles}, cfg, "balanced")[0]
        self.assertEqual((sizing["limited_by"], sizing["quantity"]), ("notional", 19))
        self.assertLessEqual(19 * (100 + costs.fill_friction("AAPL", 100.0)), 2_000)
        replay = pa._stock_sizing({"facts": facts, "candles": candles}, {"risk_overrides": {"max_position_pct": 0.2}},
                                  "balanced")[0]
        self.assertEqual(replay["quantity"], 20)


if __name__ == "__main__":
    unittest.main()
