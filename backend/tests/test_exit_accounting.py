"""Regular-hours stops (H5), the losing-exit breaker (H6) and realized option P&L (H9). No network."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import patch

from backend import lists, option_chain, paper_automation as pa, risk, standing, venues, workspace
from backend.paper import process_live_account, submit_order, transaction
from backend.tests.test_exit_engine import ProfileCase, custom
from backend.tests.test_wave2_automation import CLOCK, Case, trade

CODE = "SPY261221C00500000"
OPEN = datetime(2026, 12, 15, 14, 30, tzinfo=UTC)
CLOSE = datetime(2026, 12, 15, 21, 0, tzinfo=UTC)
NEXT = OPEN + timedelta(days=1)


class RegularHoursTests(ProfileCase):
    def overnight(self, **changes):
        with patch.dict("os.environ", {"INVEST_ALLOW_OVERNIGHT": "1"}):
            # D1 (owner, 2026-12-22): only swing positions may hold overnight.
            _, row = self.managed(custom(flatten="none", **{"horizon": "swing", **changes}).to_dict(),
                                  opened=CLOSE - timedelta(minutes=5))
        data = dict(json.loads(row["exit_state"]), allow_overnight=True)
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET exit_state=?", (json.dumps(data),))

    def test_extended_hours_prints_never_trigger_a_stop(self):
        self.overnight()
        for at in (CLOSE + timedelta(minutes=30), NEXT - timedelta(minutes=30)):
            trade(self.db, "AAPL", 50, at)
            self.assertEqual(pa.monitor_exits(self.db, now=at + timedelta(seconds=5)), [])
            self.assertEqual(pa.monitor_exits(self.db, now=at + timedelta(minutes=2)), [])
        trade(self.db, "AAPL", 90, NEXT + timedelta(seconds=5))
        [(_, reason, status)] = pa.monitor_exits(self.db, now=NEXT + timedelta(seconds=8))
        self.assertEqual((reason, status), ("stop_loss", "submitted"))

    def test_a_stop_in_the_entry_minute_is_seen_after_a_rebound(self):
        filled = OPEN + timedelta(seconds=20)
        self.managed(custom().to_dict(), opened=filled)
        trade(self.db, "AAPL", 50, OPEN + timedelta(seconds=10))             # before the fill: not this position's
        trade(self.db, "AAPL", 100, OPEN + timedelta(seconds=25))
        self.assertEqual(pa.monitor_exits(self.db, now=OPEN + timedelta(seconds=62)), [])
        self.assertEqual(self.pos()["exit_state"]["state"]["bars_held"], 0)  # a part-minute is no held bar

    def test_a_stop_tick_between_polls_of_the_entry_minute_exits(self):
        self.managed(custom().to_dict(), opened=OPEN + timedelta(seconds=20))
        trade(self.db, "AAPL", 50, OPEN + timedelta(seconds=22))
        trade(self.db, "AAPL", 100, OPEN + timedelta(seconds=23))
        [event] = pa.monitor_exits(self.db, now=OPEN + timedelta(seconds=62))
        self.assertEqual(event[1:], ("stop_loss", "submitted"))

    def bar(self, *prints):
        """Prints of one later minute as (price, second, seconds late); returns the exit events after it closed."""
        self.managed(custom().to_dict(), opened=OPEN + timedelta(seconds=20))
        minute = OPEN + timedelta(minutes=2)
        for price, second, late in prints:
            at = minute + timedelta(seconds=second)
            trade(self.db, "AAPL", price, at)
            with transaction(self.db) as c:
                c.execute("UPDATE observations SET received_at_utc=? WHERE source_time_ms=?",
                          ((at + timedelta(seconds=late)).isoformat(timespec="microseconds"), int(at.timestamp() * 1000)))
        return [event[1] for event in pa.monitor_exits(self.db, now=minute + timedelta(minutes=4))]

    def test_a_late_print_does_not_hide_an_on_time_stop(self):
        self.assertEqual(self.bar((50, 5, 1), (100, 10, 1), (101, 15, 120)), ["stop_loss"])

    def test_a_late_print_alone_still_never_stops_out(self):
        self.assertEqual(self.bar((100, 5, 1), (50, 10, 120), (100, 15, 1)), [])

    def test_a_latched_stock_stop_never_hides_the_session_flatten(self):
        self.managed(custom(flatten="session_close").to_dict(), opened=OPEN)
        with transaction(self.db) as c:
            pa._latch(c, dict(c.execute("SELECT * FROM automation_positions").fetchone()), "stop_loss")
        trade(self.db, "AAPL", 99, OPEN + timedelta(seconds=5))              # long stale by the close
        flatten = CLOSE - pa.SESSION_FLATTEN_LEAD
        self.assertEqual(pa.monitor_exits(self.db, now=flatten - timedelta(seconds=5)), [])
        [event] = pa.monitor_exits(self.db, now=flatten + timedelta(seconds=5))
        self.assertEqual(event[1:], ("session_flatten", "submitted"))

    def test_a_lost_scale_out_keeps_its_exit_state_exact(self):
        _, row = self.managed(custom().to_dict(), opened=OPEN)
        data = dict(json.loads(row["exit_state"]), pending={"quantity": 2, "levels": 1})
        with transaction(self.db) as c:
            c.execute("INSERT INTO tickets VALUES ('lost','live','AAPL','SELL',2,'105','unconfirmed',?,NULL)", (OPEN.isoformat(),))
            c.execute("""UPDATE automation_positions SET venue='webull', status='exiting', exit_ref='lost', exit_state=?,
                         exit_reason='scale_out', exit_at=?""", (json.dumps(data), OPEN.isoformat()))
            pa.shelve_unanswered_sell(c, row["id"], NEXT)
        state = self.pos()["exit_state"]
        self.assertEqual((self.pos()["quantity"], state["state"]["remaining_quantity"], state["state"]["scaled_levels_done"],
                          state["pending"]), (8, 8, 1, None))
        with transaction(self.db) as c:
            pa.settle_late_reports(c, "live", [dict(ref="lost", side="SELL", status="cancelled", filled_qty="1", price="105")])
        self.assertEqual((self.pos()["quantity"], self.pos()["exit_state"]["state"]["remaining_quantity"]), (9, 9))
        [fill] = self.rows("SELECT realized, at FROM standing_exit_fills")
        self.assertEqual((Decimal(fill["realized"]), fill["at"][:10]), (5, "2026-12-15"))     # booked when it was sent

    def test_held_bars_count_regular_minutes_only(self):
        self.overnight()
        minutes = [CLOSE - timedelta(minutes=3), CLOSE + timedelta(minutes=1), CLOSE + timedelta(hours=2),
                   NEXT - timedelta(hours=1), NEXT, NEXT + timedelta(minutes=1)]
        for at in minutes:
            trade(self.db, "AAPL", 100, at)
        pa.monitor_exits(self.db, now=NEXT + timedelta(minutes=2, seconds=1))
        self.assertEqual(self.pos()["exit_state"]["state"]["bars_held"], 3)

    def test_fixed_plan_stop_also_ignores_after_hours(self):
        self.position(entry=100, opened=CLOSE - timedelta(minutes=5))
        self.hold_shares(5)
        trade(self.db, "AAPL", 50, CLOSE + timedelta(minutes=10))
        self.assertEqual(pa.monitor_exits(self.db, now=CLOSE + timedelta(minutes=10, seconds=5)), [])


class StopOutBreakerTests(Case):
    def result(self, run, position, reason, price, order=None, strategy="ema_cross", sold=1, quantity=1):
        with transaction(self.db) as c:
            standing.record_exit(c, {"id": position, "entry_price": "5", "quantity": quantity, "instrument": "option",
                                     "exit_order": None, "exit_ref": order or position, "exit_plan": '{"stop_loss":3.25}',
                                     "run": run, "entry_strategy": strategy, "exit_reason": reason}, price, sold, CLOCK)
            return (standing.forced_strategies(c, run, CLOCK), standing.strategy_day(c, run, CLOCK)[strategy])

    def setUp(self):
        super().setUp()
        self.run_id = self.start(mode="sma")["run"]["id"]

    def test_two_losing_trailing_stops_force_the_strategy_out(self):
        self.assertEqual(self.result(self.run_id, "a", "trailing_stop", 4)[0], set())
        forced, day = self.result(self.run_id, "b", "break_even_stop", 4.9)
        self.assertEqual((forced, day["stop_streak"], day["forced_out"]), ({"ema_cross"}, 2, True))

    def test_profitable_stops_do_not_count(self):
        self.result(self.run_id, "a", "stop_loss", 3)
        self.assertEqual(self.result(self.run_id, "b", "trailing_stop", 7)[0], set())
        self.assertEqual(self.result(self.run_id, "c", "stop_loss", 3)[0], set())

    def test_only_a_finished_position_counts_with_its_lifetime_result(self):
        ids = {}
        for name, created in (("late", CLOCK), ("carried", CLOCK - timedelta(days=1))):
            with transaction(self.db) as c:
                pa._insert_position(c, pa._run(c, self.run_id), {"id": None, "symbol": "SPY"}, code=CODE,
                                    instrument="option", venue="local", quantity=2, entry_price=5,
                                    plan=risk.build_exit_plan(5.0, stop_pct=0.35, expiry="2026-12-21"), sizing={},
                                    gates={}, opened_at=created.isoformat())
                [ids[name]] = c.execute("SELECT id FROM automation_positions ORDER BY rowid DESC LIMIT 1").fetchone()
                c.execute("UPDATE automation_positions SET created_at=? WHERE id=?", (created.isoformat(), ids[name]))

        def close(name):
            with transaction(self.db) as c:
                c.execute("UPDATE automation_positions SET status='closed' WHERE id=?", (ids[name],))

        self.result(self.run_id, "a", "stop_loss", 3)
        # A losing first part of an open position is not a stop-out, and it finishes with a profit.
        self.assertEqual(self.result(self.run_id, ids["late"], "trailing_stop", 4.5, order="l1", quantity=2)[0], set())
        close("late")
        self.assertEqual(self.result(self.run_id, ids["late"], "trailing_stop", 9, order="l2")[0], set())
        # Yesterday's scale-out gain belongs to the same position.
        self.result(self.run_id, "b", "stop_loss", 3)
        with transaction(self.db) as c:
            standing.record_exit(c, {"id": ids["carried"], "entry_price": "5", "quantity": 2, "instrument": "option",
                                     "exit_order": None, "exit_ref": "c1", "exit_plan": '{"stop_loss":3.25}',
                                     "run": self.run_id, "entry_strategy": "ema_cross", "exit_reason": "scale_out"},
                                 9, 1, CLOCK - timedelta(days=1) + timedelta(minutes=1))
        close("carried")
        self.assertEqual(self.result(self.run_id, ids["carried"], "trailing_stop", 4, order="c2")[0], set())
        # Two finished net losers in a row still force the strategy out.
        self.result(self.run_id, "x", "stop_loss", 3)
        self.assertEqual(self.result(self.run_id, "y", "trailing_stop", 4)[0], {"ema_cross"})

    def late_middle(self, price):
        """A loses, B closes with an unknown price, C loses, then B's price arrives. Returns the latch before and after."""
        ids = {}
        for minute, name in enumerate("abc"):
            with transaction(self.db) as c:
                pa._insert_position(c, pa._run(c, self.run_id), {"id": None, "symbol": "SPY"}, code=CODE,
                                    instrument="option", venue="webull", quantity=1, entry_price=5, gates={},
                                    sizing={}, plan=risk.build_exit_plan(5.0, stop_pct=0.35, expiry="2026-12-21"),
                                    opened_at=CLOCK.isoformat())
                [ids[name]] = c.execute("SELECT id FROM automation_positions ORDER BY rowid DESC LIMIT 1").fetchone()
                at = standing.stamp(CLOCK - timedelta(minutes=9 - minute))
                sale = [dict(ref="late", sold=1, at=at, reason="stop_loss", entry="5", stop=3.25)] if name == "b" else None
                c.execute("""UPDATE automation_positions SET status='closed', closed_at=?, exit_ref=?, exit_reason='stop_loss',
                             entry_strategy='ema_cross', sizing=json_patch(sizing,?) WHERE id=?""",
                          (at, "late" if sale else name, json.dumps({"exit_unpriced": sale}), ids[name]))
                row = dict(c.execute("SELECT * FROM automation_positions WHERE id=?", (ids[name],)).fetchone())
                if not sale:
                    standing.record_exit(c, row, 4, 1, datetime.fromisoformat(at))
        with transaction(self.db) as c, patch.object(pa, "datetime", self.frozen()):
            before = standing.forced_strategies(c, self.run_id, CLOCK)
            pa.settle_late_reports(c, "live", [dict(ref="late", side="SELL", status="filled", filled_qty="1", price=price)])
            return before, standing.forced_strategies(c, self.run_id, CLOCK), standing.strategy_day(c, self.run_id, CLOCK)

    def frozen(self):
        class At(datetime):
            @classmethod
            def now(cls, tz=None):
                return CLOCK
        return At

    def unknown(self, *reasons):
        """Positions that closed one minute apart today for ``reasons``, each with a sale Webull never priced."""
        with transaction(self.db) as c:
            for minute, reason in enumerate(reasons):
                pa._insert_position(c, pa._run(c, self.run_id), {"id": None, "symbol": "SPY"}, code=CODE,
                                    instrument="option", venue="webull", quantity=1, entry_price=5, gates={},
                                    sizing={}, plan=risk.build_exit_plan(5.0, stop_pct=0.35, expiry="2026-12-21"),
                                    opened_at=CLOCK.isoformat())
                at = standing.stamp(CLOCK - timedelta(minutes=9 - minute))
                c.execute("""UPDATE automation_positions SET status='closed', closed_at=?, exit_ref=?, exit_reason=?,
                             entry_strategy='ema_cross', sizing=json(?) WHERE rowid=last_insert_rowid()""",
                          (at, f"u{minute}", reason, json.dumps({"exit_unpriced": [dict(
                              ref=f"u{minute}", sold=1, at=at, reason=reason, entry="5", stop=3.25)]})))
            standing.review_stops(c, self.run_id, "ema_cross", CLOCK)
            with patch.object(pa, "datetime", self.frozen()), patch.object(standing, "armed", return_value=True):
                return pa._selection_entry_refusal(c, {"run_id": self.run_id, "symbol": "SPY"},
                                                   {"authorizing": {"strategies": ["ema_cross"], "selection_id": "none"}})

    def test_two_stops_with_unknown_results_refuse_the_strategy(self):
        reason = self.unknown("stop_loss", "trailing_stop")
        self.assertIn("stop-out limit", reason)
        self.assertIn("unconfirmed", reason)
        with transaction(self.db) as c, patch.object(pa, "datetime", self.frozen()):
            pa.settle_late_reports(c, "live", [dict(ref="u0", side="SELL", status="filled", filled_qty="1", price="6")])
            self.assertEqual(standing.forced_strategies(c, self.run_id, CLOCK), set())

    def test_other_exits_with_unknown_results_do_not_count(self):
        self.assertNotIn("stop-out limit", self.unknown("stop_loss", "take_profit") or "")

    def test_a_late_profit_between_two_stops_releases_the_strategy(self):
        before, after, day = self.late_middle("9")
        self.assertEqual((before, after, day["ema_cross"]["stop_streak"]), ({"ema_cross"}, set(), 1))

    def test_a_late_loss_between_two_stops_keeps_it_out(self):
        before, after, day = self.late_middle("4")
        self.assertEqual((before, after, day["ema_cross"]["stop_streak"]), ({"ema_cross"}, {"ema_cross"}, 3))

    def test_closing_an_old_position_never_reads_unrelated_fills(self):
        with transaction(self.db) as c:
            created = CLOCK - timedelta(days=30)
            pa._insert_position(c, pa._run(c, self.run_id), {"id": None, "symbol": "SPY"}, code=CODE, instrument="option",
                                venue="local", quantity=1, entry_price=5, sizing={}, gates={}, opened_at=created.isoformat(),
                                plan=risk.build_exit_plan(5.0, stop_pct=0.35, expiry="2026-12-21"))
            [old] = c.execute("SELECT id FROM automation_positions").fetchone()
            c.execute("UPDATE automation_positions SET created_at=?, status='closed' WHERE id=?", (created.isoformat(), old))
            c.executemany("INSERT INTO standing_exit_fills VALUES (?,?,'ema_cross',?,'-1',NULL,'stop_loss')",
                          [(f"ticket:x{n}|p{n}", self.run_id, standing.stamp(CLOCK - timedelta(days=2))) for n in range(5000)])
            row = dict(c.execute("SELECT * FROM automation_positions").fetchone(), exit_ref="old", exit_reason="stop_loss",
                       entry_strategy="ema_cross")
            steps = []
            c.set_progress_handler(lambda: steps.append(1), 100)
            standing.record_exit(c, row, 4, 1, CLOCK)
            c.set_progress_handler(None, 0)
        self.assertLess(len(steps), 100)                                     # reading 5000 fills takes several hundred

    def test_partial_fills_of_one_stop_out_count_once(self):
        self.result(self.run_id, "a", "stop_loss", 3, order="first", quantity=2)
        forced, day = self.result(self.run_id, "a", "stop_loss", 3, order="second")
        self.assertEqual((forced, day["stop_streak"], day["exits"]), (set(), 1, 2))
        self.assertEqual(self.result(self.run_id, "b", "stop_loss", 3)[0], {"ema_cross"})


class OptionProfitTests(Case):
    def fill(self, side, quantity, price, ref):
        quote = {"bid": float(price), "ask": float(price), "time": int(CLOCK.timestamp() * 1000)}
        with patch.object(option_chain, "listed", return_value=[{"symbol": CODE}]), \
                patch.object(option_chain, "quotes", return_value={CODE: quote}), \
                patch.object(option_chain, "executable", return_value=Decimal(price)):
            return venues.submit(self.db, "live", CODE, True, side, quantity, Decimal(price), ref)

    def book(self):
        [book] = [p for p in workspace.workspace(self.db)["portfolios"] if p["id"] == "live"]
        return book

    def setUp(self):
        super().setUp()
        workspace.initialize_workspace(self.db)

    def test_local_option_sales_book_realized_profit_and_reach_the_alert(self):
        self.fill("BUY", 3, "1.00", "buy")
        self.fill("SELL", 1, "1.50", "first")
        self.fill("SELL", 2, "0.70", "second")
        self.assertEqual(Decimal(self.rows("SELECT realized FROM paper_accounts WHERE id='live'")[0]["realized"]), -10)
        sells = {(t["qty"], Decimal(t["realized_pnl"])) for t in self.book()["tickets"] if t["side"] == "SELL"}
        self.assertEqual(sells, {(1, Decimal(50)), (2, Decimal(-60))})
        self.assertNotIn("realized_pnl", next(t for t in self.book()["tickets"] if t["side"] == "BUY"))
        totals = self.rows("SELECT realized, unrealized, total FROM paper_pnl ORDER BY id")
        self.assertEqual([Decimal(row["unrealized"]) for row in totals], [100, 0])

    @patch("backend.costs.fill_friction", new=lambda *args, **kwargs: 0.0)   # H3 friction is tested elsewhere
    def test_a_later_stock_sale_reports_only_its_own_profit(self):
        trade(self.db, "SPY", 10, CLOCK - timedelta(seconds=9))
        self.stock("buy", 10, 1)
        self.fill("BUY", 1, "1.00", "buy")
        self.fill("SELL", 1, "1.50", "sell")
        self.stock("sell", 12, 5)
        with patch.object(lists.auth, "require_profile_write"):
            request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
                feed=SimpleNamespace(db_path=self.db))), cookies={})
            fills = lists.fills(workspace.DEFAULT_PROFILE_ID, request, 0)["fills"]
        self.assertEqual([Decimal(f["realized_pnl"]) for f in fills if f["side"] == "sell"], [2])

    def stock(self, side, price, seconds):
        with transaction(self.db) as c:
            submit_order(c, "live", "SPY", side, side, 1, None)
        trade(self.db, "SPY", price, CLOCK + timedelta(seconds=seconds))
        process_live_account(self.db)

    def test_an_old_sale_without_a_profit_row_stays_unavailable(self):
        with transaction(self.db) as c:
            c.execute("INSERT INTO tickets VALUES ('old','live',?,'SELL',1,'1','filled',?,NULL)", (CODE, CLOCK.isoformat()))
        self.assertIsNone(self.book()["tickets"][0]["realized_pnl"])

    def test_exit_alerts_reach_the_portfolio(self):
        _, row = self.position(code=CODE, instrument="option", entry=2.0, quantity=1,
                               plan=risk.build_exit_plan(2.0, stop_pct=0.35, expiry="2026-12-21"))
        with transaction(self.db) as c:
            pa._alert(c, row["id"], "exit_failed", "Exit failed 10 times.", CLOCK)
        [alert] = self.book()["exit_alerts"]
        self.assertEqual((alert["id"], alert["contract"], alert["code"]), (row["id"], CODE, "exit_failed"))

    def test_scale_out_is_booked_after_the_position_shrinks(self):
        _, row = self.position(entry=100, quantity=4)
        seen = []
        with transaction(self.db) as c:
            c.execute("INSERT INTO tickets VALUES ('out','live','AAPL','SELL',4,'105','filled',?,NULL)", (CLOCK.isoformat(),))
            c.execute("UPDATE automation_positions SET status='exiting', exit_ref='out', venue='webull'")
            pa.reconcile_exit_fill(c, {"ref": "out", "side": "SELL", "status": "filled", "price": "105"})

        def record(connection, row, price, sold, now):
            seen.append(connection.execute("SELECT status FROM automation_positions").fetchone()[0])

        with patch.object(standing, "record_exit", record):
            pa._settle_exit(self.db, row, CLOCK)
        self.assertEqual(seen, ["closed"])
