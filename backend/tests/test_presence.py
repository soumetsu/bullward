"""Welcome back summary: presence heartbeat, threshold, once-per-absence dismissal and the away-window summary.
Deterministic: fixed clock, temporary SQLite database, no network."""
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from backend import main, presence
from backend.observations import initialize_database
from backend.paper import stamp
from backend.tests import test_wave2_automation as wave2
from backend.workspace import DEFAULT_PROFILE_ID

NOW = datetime(2026, 12, 16, 18, 0, tzinfo=UTC)
PROFILE = DEFAULT_PROFILE_ID
OTHER = "00000000-0000-4000-8000-0000000000aa"
BOOK = "11111111-1111-4111-8111-111111111111"


class PresenceCase(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory(dir=Path.cwd())
        self.db = Path(self.directory.name) / "presence.sqlite3"
        initialize_database(self.db)
        with self.sql() as c:
            c.execute("INSERT INTO workstation_profiles VALUES (?, 'Other', '●', '')", (OTHER,))
            c.execute("INSERT INTO paper_accounts (id, symbol, cash) VALUES (?, 'MSFT', '1000')", (BOOK,))
            c.execute("INSERT INTO paper_portfolios (id, profile_id, name, symbol) VALUES (?, ?, 'Swing', '★')",
                      (BOOK, PROFILE))
            c.execute("INSERT INTO observations (source, ticker, source_time_ms, received_at_utc, source_message_json)"
                      " VALUES ('test', 'AAPL', 1, ?, '{}')", (stamp(NOW),))
        self.orders = 0
        self.reminder = patch.object(presence, "schwab_reminder", return_value=None)
        self.reminder.start()
        self.addCleanup(self.reminder.stop)

    def tearDown(self):
        self.directory.cleanup()

    def sql(self):
        connection = sqlite3.connect(self.db)
        connection.execute("PRAGMA foreign_keys = ON")

        class Ctx:
            def __enter__(_):
                return connection

            def __exit__(_, kind, *rest):
                if kind is None:
                    connection.commit()
                connection.close()
        return Ctx()

    def seen(self, minutes_ago, profile=PROFILE):
        presence.record_presence(self.db, profile, now=NOW - timedelta(minutes=minutes_ago))

    def summary(self, threshold=30, now=NOW, profile=PROFILE):
        return presence.welcome_back(self.db, profile, threshold, now=now)

    def order(self, book, side, status, minutes_ago, realized=None, symbol="AAPL"):
        self.orders += 1
        at = stamp(NOW - timedelta(minutes=minutes_ago))
        with self.sql() as c:
            order_id = c.execute(
                """INSERT INTO paper_orders (account_id, request_id, symbol, action, side, quantity, submitted_at,
                   after_id, status) VALUES (?, ?, ?, ?, ?, 1, ?, 1, ?) RETURNING id""",
                (book, f"r{self.orders}", symbol, side, side, at, status)).fetchone()[0]
            if realized is not None:
                c.execute("INSERT INTO paper_fills VALUES (?, 1, '100', ?)", (order_id, at))
                c.execute("""INSERT INTO paper_pnl (account_id, symbol, event, event_key, event_time, price_time, price,
                             cash, shares, realized, unrealized, total) VALUES (?, ?, 'Fill', ?, ?, ?, '100', '0', 0,
                             ?, '0', ?)""", (book, symbol, str(order_id), at, at, str(realized), str(realized)))

    def make_run(self, book="live", enabled=1, started_minutes_ago=600, run_id="run-1", symbols=("AAPL",)):
        with self.sql() as c:
            c.execute("""INSERT INTO paper_automation_runs (id, book, symbol, interval, strategy, short_window,
                         long_window, started_at, enabled, test_mode) VALUES (?, ?, ?, '1m', 'sma-crossover-v1', 2, 3,
                         ?, ?, 0)""", (run_id, book, symbols[0], stamp(NOW - timedelta(minutes=started_minutes_ago)),
                                       enabled))
            c.executemany("INSERT INTO run_symbols VALUES (?, ?, 'sma')", [(run_id, s) for s in symbols])
        return run_id

    def job(self, run_id, minutes_ago, status, reason, book="live", symbol="AAPL"):
        cutoff = NOW - timedelta(minutes=minutes_ago)
        with self.sql() as c:
            c.execute("""INSERT INTO paper_automation_jobs (id, run_id, book, symbol, interval, strategy, candle, cutoff,
                         status, reason) VALUES (?, ?, ?, ?, '1m', 'sma-crossover-v1', ?, ?, ?, ?)""",
                      (f"{run_id}-{minutes_ago}-{symbol}", run_id, book, symbol,
                       (cutoff - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"), stamp(cutoff), status, reason))

    def exit(self, run_id, reason, minutes_ago, *, instrument="stock", entry="100", price="90", quantity=1,
             status="closed", book="live"):
        closed = stamp(NOW - timedelta(minutes=minutes_ago))
        with self.sql() as c:
            c.execute("""INSERT INTO automation_positions (id, run, book, symbol, code, instrument, venue, quantity,
                         entry_price, exit_plan, created_at, status, exit_reason, exit_price, closed_at)
                         VALUES (?, ?, ?, 'AAPL', 'AAPL', ?, 'local', ?, ?, '{}', ?, ?, ?, ?, ?)""",
                      (f"{reason}-{minutes_ago}-{status}", run_id, book, instrument, quantity, entry, closed, status,
                       reason, price, closed if status == "closed" else None))


class SchwabReminderTests(PresenceCase):
    def fake_status(self, state, days):
        client = type("Client", (), {"status": lambda self: {"state": state, "refresh_days_left": days}})()
        return patch("backend.schwab.get_client", return_value=client)

    def test_reminder_text_by_state(self):
        self.reminder.stop()
        try:
            with self.fake_status("expiring", 0.5):
                note = presence.schwab_reminder()
            self.assertEqual(note["severity"], "warn")
            self.assertIn("about 12 hours", note["text"])
            with self.fake_status("expired", 0):
                self.assertEqual(presence.schwab_reminder()["severity"], "bad")
            for state in ("ok", "needs_login", "unconfigured"):
                with self.fake_status(state, 5):
                    self.assertIsNone(presence.schwab_reminder())
            with patch("backend.schwab.get_client", side_effect=RuntimeError("boom")):
                self.assertIsNone(presence.schwab_reminder())
        finally:
            self.reminder.start()

    def test_reminder_opens_window_without_other_activity_and_is_appended(self):
        self.seen(120)
        self.assertFalse(self.summary()["away"])
        note = {"severity": "warn", "text": "Your Schwab login expires in about 5 hours."}
        with patch.object(presence, "schwab_reminder", return_value=note):
            got = self.summary()
        self.assertTrue(got["away"])
        self.assertEqual(got["notes"], [note])


class ThresholdTests(PresenceCase):
    def test_no_presence_row_is_not_away_and_never_errors(self):
        got = self.summary()
        self.assertFalse(got["away"])
        self.assertEqual(got["orders"]["count"], 0)
        self.assertEqual(got["notes"], [])

    def test_threshold_boundary_and_clamp(self):
        self.order("live", "buy", "filled", 10, realized=0)
        self.seen(45)
        self.assertFalse(self.summary(threshold=46)["away"])
        self.assertTrue(self.summary(threshold=45)["away"])          # now - last_seen >= threshold
        self.assertEqual(self.summary(threshold=1)["threshold_minutes"], 5)
        self.assertEqual(self.summary(threshold=99_999)["threshold_minutes"], 1440)
        self.assertEqual(presence.clamp_threshold("junk"), 30)
        self.seen(4)
        self.assertFalse(self.summary(threshold=1)["away"])          # clamped to 5 minutes

    def test_quiet_absence_without_activity_or_run_is_not_away(self):
        self.seen(120)
        got = self.summary()
        self.assertFalse(got["away"])
        self.assertEqual(got["away_minutes"], 120)

    def test_active_run_alone_makes_away_true(self):
        self.make_run()
        self.seen(120)
        got = self.summary()
        self.assertTrue(got["away"])
        self.assertEqual(got["runs"][0]["status"], "running")
        self.assertIn({"severity": "info", "text": "Automation kept running and placed no orders."}, got["notes"])

    def test_activity_before_last_seen_is_excluded(self):
        self.order("live", "buy", "filled", 200, realized=0)
        self.seen(120)
        self.assertFalse(self.summary()["away"])

    def test_other_profiles_books_are_excluded(self):
        with self.sql() as c:
            c.execute("UPDATE paper_portfolios SET profile_id = ? WHERE id = ?", (OTHER, BOOK))
        self.order(BOOK, "buy", "filled", 10, realized=0)
        self.seen(120)
        self.assertFalse(self.summary()["away"])
        self.seen(120, OTHER)
        self.assertTrue(self.summary(profile=OTHER)["away"])

    def test_unknown_profile_raises_lookup(self):
        with self.assertRaises(LookupError):
            presence.record_presence(self.db, "00000000-0000-4000-8000-00000000ffff", now=NOW)
        with self.assertRaises(LookupError):
            self.summary(profile="00000000-0000-4000-8000-00000000ffff")


class OncePerAbsenceTests(PresenceCase):
    def test_dismiss_hides_until_next_heartbeat_then_next_absence_shows(self):
        self.order("live", "buy", "filled", 10, realized=0)
        self.seen(120)
        self.assertTrue(self.summary()["away"])
        self.assertTrue(self.summary()["away"])        # reading does not consume the absence
        presence.dismiss_welcome(self.db, PROFILE, now=NOW)
        self.assertFalse(self.summary()["away"])
        self.assertFalse(self.summary(now=NOW + timedelta(hours=3))["away"])   # no heartbeat since dismissal
        presence.record_presence(self.db, PROFILE, now=NOW + timedelta(minutes=1))
        later = NOW + timedelta(hours=2)
        self.order("live", "sell", "filled", -90, realized=0)  # 90 minutes after NOW
        self.assertTrue(self.summary(now=later)["away"])

    def test_dismiss_without_presence_row_creates_it(self):
        presence.dismiss_welcome(self.db, PROFILE, now=NOW)
        with self.sql() as c:
            self.assertEqual(c.execute("SELECT last_seen_at, last_welcome_dismissed_at FROM profile_presence").fetchone(),
                             (stamp(NOW), stamp(NOW)))


class SummaryTests(PresenceCase):
    def test_orders_count_all_but_realized_pnl_only_automated_positions(self):
        run_id = self.make_run()
        self.seen(120)
        self.order("live", "buy", "filled", 90, realized="40")      # manual fills: orders count, P&L does not
        self.order("live", "sell", "filled", 60, realized="65.5")
        self.order("live", "buy", "rejected", 50)
        self.order(BOOK, "buy", "filled", 40, realized="0", symbol="MSFT")
        self.order(BOOK, "sell", "filled", 30, realized="-10.25", symbol="MSFT")
        self.exit(run_id, "take_profit", 55, price="115.25")         # automated stock +15.25
        got = self.summary()
        self.assertTrue(got["away"])
        self.assertEqual(got["orders"], {"count": 5, "buys": 3, "sells": 2, "filled": 4, "rejected_or_skipped": 1})
        self.assertEqual(got["pnl"]["realized_total"], "15.25")
        self.assertEqual(sorted((b["name"], b["realized"], b["orders"]) for b in got["pnl"]["by_book"]),
                         [("Default", "15.25", 3), ("Swing", "0.00", 2)])
        self.assertEqual(got["notes"][0], {"severity": "good", "text": "Realized a gain of $15.25 while you were away."})
        self.assertIn("warn", {n["severity"] for n in got["notes"]})

    def test_manual_only_activity_leaves_realized_pnl_at_zero(self):
        self.seen(120)
        self.order("live", "sell", "filled", 30, realized="-300")
        got = self.summary()
        self.assertEqual(got["pnl"]["realized_total"], "0.00")

    def test_automated_option_uses_contract_multiplier(self):
        run_id = self.make_run()
        self.seen(120)
        self.exit(run_id, "stop_loss", 50, instrument="option", entry="1.00", price="0.50", quantity=3)  # -150
        got = self.summary()
        self.assertEqual(got["pnl"]["realized_total"], "-150.00")
        self.assertEqual(got["notes"][0]["severity"], "bad")

    def test_loss_is_bad_and_zero_with_fills_is_info(self):
        run_id = self.make_run()
        self.seen(120)
        self.exit(run_id, "stop_loss", 30, price="97")
        got = self.summary()
        self.assertEqual(got["pnl"]["realized_total"], "-3.00")
        self.assertEqual(got["notes"][0], {"severity": "bad", "text": "Realized a loss of $3.00 while you were away."})
        presence.record_presence(self.db, PROFILE, now=NOW - timedelta(minutes=20))
        with self.sql() as c:
            c.execute("DELETE FROM automation_positions")
        self.order("live", "buy", "filled", 10, realized="0")
        got = self.summary(threshold=15)
        self.assertEqual(got["pnl"]["realized_total"], "0.00")
        self.assertEqual(got["notes"][0]["severity"], "info")

    def test_exits_gates_runs_and_note_severities(self):
        run_id = self.make_run(symbols=("AAPL", "SPY"))
        self.make_run(run_id="run-old", enabled=0, started_minutes_ago=100)
        self.seen(180)
        self.exit(run_id, "stop_loss", 100)
        self.exit(run_id, "take_profit", 90, price="110")
        self.exit(run_id, "trailing_stop", 80)
        self.exit(run_id, "zero_dte_flatten", 70, instrument="option", entry="1.20", price="1.50", quantity=2)
        self.exit(run_id, "position_closed", 60, price=None)
        self.exit(run_id, "stop_loss", 500)                       # before the window
        self.exit(run_id, "stop_loss", 50, status="error")        # failed exit needs manual action
        self.job(run_id, 150, "skipped",
                 "Backend restarted while this candle was in progress. The run resumed with the next candle.")
        self.job(run_id, 140, "no_order",
                 "No contract passed the liquidity and freshness gates: spread_pct_too_wide, stale_quote.")
        self.job(run_id, 130, "no_order", "The contract failed the run's liquidity overrides: spread_pct_too_wide.")
        self.job(run_id, 120, "no_order", "Risk budget is smaller than one share's stop loss.")
        self.job(run_id, 110, "no_order", "No SMA crossover.")
        self.job("run-old", 95, "skipped", "Paper automation stopped.")
        got = self.summary()
        self.assertTrue(got["away"])
        self.assertEqual(got["exits"], {"stops": 1, "take_profits": 1, "trailing": 1, "zero_dte_flatten": 1,
                                        "time_cutoff": 0, "manual": 1})
        self.assertEqual(got["gates"]["rejections"], 3)
        self.assertEqual(got["gates"]["top_codes"][0], {"code": "spread_pct_too_wide", "count": 2})
        self.assertEqual({c["code"] for c in got["gates"]["top_codes"]},
                         {"spread_pct_too_wide", "stale_quote", "risk_budget"})
        self.assertEqual(got["pnl"]["realized_total"], "50.00")   # option exit: (1.50 - 1.20) * 2 * 100
        runs = {r["run"]: r for r in got["runs"]}
        self.assertEqual(runs[run_id]["symbols"], ["AAPL", "SPY"])
        self.assertTrue(runs[run_id]["resumed_after_restart"])
        self.assertEqual(runs[run_id]["status"], "running")
        self.assertEqual(runs["run-old"]["status"], "stopped")
        self.assertEqual(runs["run-old"]["stop_reason"], "Paper automation stopped.")
        severities = [(n["severity"], n["text"]) for n in got["notes"]]
        self.assertEqual(severities[0], ("bad", "1 managed position could not exit and need manual action."))
        self.assertIn(("good", "Realized a gain of $50.00 while you were away."), severities)
        self.assertIn(("good", "1 take-profit exit hit."), severities)
        self.assertIn(("warn", "1 stop-loss exit triggered."), severities)
        self.assertIn(("info", "1 0DTE position flattened before the close."), severities)
        self.assertIn(("warn", "3 entries blocked by risk or liquidity gates (most often spread_pct_too_wide)."),
                      severities)
        self.assertIn(("info", "The backend restarted; AAPL, SPY on Default resumed with the next candle."), severities)
        self.assertIn(("warn", "AAPL on Default stopped: Paper automation stopped."), severities)
        self.assertTrue(all(n["severity"] in ("good", "warn", "bad", "info") for n in got["notes"]))

    def test_window_is_capped_and_flagged(self):
        self.make_run()
        self.seen(60 * 24 * 30)
        got = self.summary()
        self.assertTrue(got["away"] and got["truncated"])
        self.assertEqual(got["since"], stamp(NOW - timedelta(days=30)))
        self.assertEqual(got["notes"][-1], {"severity": "info", "text": "Summary covers only the last 14 days."})

    def test_summary_is_json_serializable(self):
        self.make_run()
        self.seen(120)
        json.dumps(self.summary())


class MigrationTests(PresenceCase):
    def test_presence_table_and_window_indexes_exist(self):
        with self.sql() as c:
            names = {r[0] for r in c.execute("SELECT name FROM sqlite_master")}
            plan = " ".join(r[3] for r in c.execute(
                "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM paper_orders WHERE account_id IN ('live') "
                "AND submitted_at >= '2026' AND submitted_at < '2027'"))
        self.assertTrue({"profile_presence", "paper_orders_account_submitted", "paper_pnl_account_time",
                         "paper_automation_jobs_book_cutoff", "automation_positions_book_closed",
                         "tickets_book_submitted", "paper_automation_runs_book_started"} <= names)
        self.assertIn("paper_orders_account_submitted", plan)


class EndpointTests(PresenceCase):
    def setUp(self):
        super().setUp()
        self.feed = patch.object(main.app.state, "feed", type("Feed", (), {"db_path": self.db})(), create=True)
        self.feed.start()

    def tearDown(self):
        self.feed.stop()
        super().tearDown()

    def test_heartbeat_summary_and_dismiss_routes(self):
        status, body = wave2.asgi("POST", f"/api/profiles/{PROFILE}/presence")
        self.assertEqual(status, 200)
        self.assertEqual(body["profile_id"], PROFILE)
        status, body = wave2.asgi("GET", f"/api/profiles/{PROFILE}/welcome-back", query="threshold_minutes=2")
        self.assertEqual((status, body["away"], body["threshold_minutes"]), (200, False, 5))
        self.assertEqual(wave2.asgi("POST", f"/api/profiles/{PROFILE}/presence/dismiss")[0], 200)
        self.assertEqual(wave2.asgi("GET", "/api/profiles/00000000-0000-4000-8000-00000000ffff/welcome-back")[0], 404)
        self.assertEqual(wave2.asgi("POST", "/api/profiles/not-a-uuid/presence")[0], 422)


if __name__ == "__main__":
    unittest.main()
