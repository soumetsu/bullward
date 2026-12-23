"""Prompt 87 A follow-ups (AS-1, D1): positions opened before the flat-by-close rule also close with their session."""
from datetime import UTC, datetime, timedelta
import json
import unittest

from backend import exits, paper_automation as pa, risk
from backend.paper import transaction
from backend.tests.test_wave2_automation import CLOCK, Case

CODE = "AAPL270115C00100000"
CLOSE = datetime(2026, 12, 15, 20, 55, tzinfo=UTC)             # 15:55 ET, five minutes before the close
EXPIRY_CUTOFF = datetime(2027, 1, 14, 20, 30, tzinfo=UTC)


class ExistingOptionTests(Case):
    AUTO = {"selection": "auto", "horizon_mode": "auto", "ai_review": False}

    def option(self, *, horizon=None, policy=None, interval="15m", cutoff=EXPIRY_CUTOFF, **run):
        """An open Webull option as an earlier version stored it. ``policy`` is the entry's frozen facts."""
        run_id = self.start(**(run or {"mode": "sma"}))["run"]["id"]
        plan = risk.build_exit_plan(2.00, stop_distance=0.50, take_profit=3.00, time_cutoff=cutoff)
        facts = {"entry_policy": policy} if policy else {}
        with transaction(self.db) as c:
            c.execute("PRAGMA defer_foreign_keys = ON")
            c.execute("INSERT INTO decision_snapshots (id, snapshot_json) VALUES ('s', ?)",
                      (json.dumps({"facts": facts}),))
            c.execute("""INSERT INTO paper_automation_jobs (id, run_id, book, symbol, interval, strategy, candle, cutoff,
                         status, snapshot_id) VALUES ('j', ?, 'live', 'AAPL', ?, 'auto', 'c', 'c', 'filled', 's')""",
                      (run_id, interval))
            pa._insert_position(c, pa._run(c, run_id), {"id": "j", "symbol": "AAPL"}, code=CODE, instrument="option",
                                venue="webull", quantity=1, entry_price=2.00, plan=plan, sizing={},
                                gates={"ok": True, "reasons": []}, opened_at=CLOCK.isoformat())
            c.execute("UPDATE automation_positions SET created_at=?", (CLOCK.isoformat(),))
        return dict(self.rows("SELECT * FROM automation_positions")[0])

    def reason(self, row, now, quotes=None):
        decision = pa._evaluate(self.db, row, now, quotes or {})[0]
        return decision and decision.reason

    def test_an_intraday_option_closes_with_its_entry_session(self):
        row = self.option(policy={"horizon": "intraday"})
        self.assertIsNone(self.reason(row, CLOSE - timedelta(seconds=1)))
        self.assertEqual(self.reason(row, CLOSE), "session_flatten")                       # with no quote at all
        self.assertEqual(self.reason(row, CLOSE + timedelta(days=1, hours=-5)), "session_flatten")   # after downtime

    def test_a_swing_option_keeps_its_expiry_cutoff(self):
        row = self.option(policy={"horizon": "swing"}, interval="1d")
        self.assertIsNone(self.reason(row, CLOSE + timedelta(days=2)))
        self.assertEqual(self.reason(row, EXPIRY_CUTOFF), "time_cutoff")

    def test_an_older_entry_without_a_policy_uses_its_interval_in_an_auto_run(self):
        self.assertEqual(self.reason(self.option(**self.AUTO), CLOSE), "session_flatten")

    def test_an_older_daily_entry_in_an_auto_run_is_a_swing_position(self):
        self.assertIsNone(self.reason(self.option(interval="1d", **self.AUTO), CLOSE))

    def test_an_earlier_cutoff_is_kept(self):
        early = CLOSE - timedelta(minutes=25)                                              # 15:30 ET, as for 0DTE
        row = self.option(policy={"horizon": "intraday"}, cutoff=early)
        self.assertEqual(self.reason(row, early), "time_cutoff")

    @unittest.skipUnless("session_flatten" in pa.FORCED_EXITS, "needs the A-exec exit routing")
    def test_the_session_close_exit_routes_on_a_delayed_quote(self):
        row = self.option(policy={"horizon": "intraday"})
        delayed = {CODE: {"bid": 1.9, "ask": 2.1, "delayed": True, "quote_time_ms": int(CLOCK.timestamp() * 1000)}}
        self.assertEqual(self.reason(row, CLOSE, delayed), "session_flatten")
        self.assertIsNotNone(pa._exit_price(self.db, row, delayed, "session_flatten", CLOSE))
        self.assertIsNone(pa._exit_price(self.db, row, delayed, "stop_loss", CLOSE))


class ExistingStockTests(unittest.TestCase):
    def test_a_stored_intraday_profile_that_holds_overnight_is_closed_with_the_session(self):
        for horizon, flatten in (("intraday", "session_close"), ("swing", "none")):
            profile = exits.ExitProfile(horizon=horizon, stop_atr=2.0, flatten="none").to_dict()
            live = pa._live_profile({"profile": profile, "interval": "15m", "allow_overnight": True})
            self.assertEqual(live.flatten, flatten)


if __name__ == "__main__":
    unittest.main()
