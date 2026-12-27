"""Protective SELLs reach a fill or stay visibly protected: cancel and reprice, partial fills, mandatory exits on
stale quotes, stale entries and order tracking between polls (X1: C7, C8/T1, T12, T13, T19). No network."""

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
import json
import threading
from unittest.mock import patch

import pytest

from backend import option_chain, paper_automation as pa, risk, venues, webull
from backend.paper import process_live_account, transaction
from backend.tests.fake_webull import FakeWebull
from backend.tests.test_wave2_automation import CLOCK, Case, trade

CODE = "SPY261221C00500000"


def quote(bid, at):
    ms = int(at.timestamp() * 1000)
    return {CODE: {"bid": bid, "ask": bid + 0.05, "time": ms, "quote_time_ms": ms}}


class WebullExitCase(Case):
    def setUp(self):
        super().setUp()
        pa._quote_seen.clear()
        self.broker = FakeWebull()
        self.broker.shares[CODE] = (3, Decimal("2.00"))
        self.at = CLOCK
        case = self

        class Moving(pa.datetime.__mro__[1]):
            @classmethod
            def now(cls, tz=None):
                return case.at if tz is None else case.at.astimezone(tz)

        # Stopped by Case.tearDown, last patched first.
        for stub in (patch.object(venues, "sandbox", self.broker), patch.object(venues, "datetime", Moving),
                     patch.object(pa, "datetime", Moving), patch.object(venues, "now", lambda: case.at.isoformat()),
                     patch.object(option_chain, "quotes", side_effect=ValueError("no quote source"))):
            stub.start()
            self.clocks.append(stub)
        self.run_id, self.row = self.position(
            code=CODE, instrument="option", venue="webull", entry=2.0, quantity=3, opened=CLOCK - timedelta(minutes=5),
            plan=risk.build_exit_plan(2.0, stop_pct=0.35, take_profit_pct=0.5, expiry="2026-12-21"))
        self.broker.link(self.db)

    def tearDown(self):
        self.clocks.reverse()
        super().tearDown()

    def step(self, seconds, bid=None, quotes=None):
        self.at += timedelta(seconds=seconds)
        rows = quotes if quotes is not None else quote(bid, self.at)
        venues.track_orders(self.db, self.at)
        return pa.monitor_exits(self.db, now=self.at, option_quotes=lambda codes: rows)

    def pos(self):
        [row] = self.rows("SELECT * FROM automation_positions")
        return dict(row, sizing=json.loads(row["sizing"]))

    def sells(self):
        return [(o["limit_price"], o["total_quantity"], o["status"]) for o in self.broker.orders.values()
                if o["side"] == "SELL"]


class RepriceTests(WebullExitCase):
    def test_unfilled_stop_is_cancelled_confirmed_and_repriced_until_it_fills(self):
        self.step(0, 1.20)
        self.assertEqual(self.sells(), [("1.20", "3", "SUBMITTED")])
        self.step(5, 0.90)
        self.assertEqual(self.sells(), [("1.20", "3", "SUBMITTED")])   # still inside its time limit
        self.step(10, 0.90)
        self.assertEqual(self.sells(), [("1.20", "3", "CANCELLED"), ("0.85", "3", "SUBMITTED")])
        self.step(15, 0.80)
        self.assertEqual(self.sells()[-1], ("0.72", "3", "SUBMITTED"))
        self.assertEqual(self.pos()["exit_attempts"], 1)               # reprices are not failed attempts
        [ref] = [r for r, o in self.broker.orders.items() if o["status"] == "SUBMITTED"]
        self.broker.fill(ref, 3, "0.80")
        self.step(5, 0.80)
        self.assertEqual((self.pos()["status"], self.pos()["exit_reason"]), ("closed", "stop_loss"))

    def test_partial_fill_reroutes_the_remainder_even_after_a_bounce(self):
        self.step(0, 1.20)
        [ref] = self.broker.orders
        self.broker.fill(ref, 1, "1.20")
        self.step(15, 1.60)                                            # above the stop again
        self.assertEqual(self.sells(), [("1.20", "3", "CANCELLED"), ("1.52", "2", "SUBMITTED")])
        self.assertEqual((self.pos()["status"], self.pos()["quantity"]), ("exiting", 2))

    def test_unknown_cancel_outcome_never_creates_a_second_live_sell(self):
        self.step(0, 1.20)
        self.broker.fail = {"orders/cancel": [webull.WebullError("unavailable", 503)] * 2,
                            "orders/get": [webull.WebullError("unavailable", 503)] * 2}
        self.step(16, 0.90)
        self.step(5, 0.90)
        self.assertEqual(self.sells(), [("1.20", "3", "SUBMITTED")])
        self.assertEqual(self.pos()["status"], "exiting")
        self.step(5, 0.90)
        self.assertEqual([s[2] for s in self.sells()], ["CANCELLED", "SUBMITTED"])

    def test_fill_that_beats_the_cancel_closes_the_position(self):
        self.step(0, 1.20)
        [ref] = self.broker.orders
        self.broker.fill(ref, 3, "1.20")
        self.step(16, 0.90)
        self.assertEqual(self.pos()["status"], "closed")
        self.assertEqual(len(self.broker.orders), 1)

    def test_a_target_is_reevaluated_instead_of_chased(self):
        self.step(0, 3.10)
        self.assertEqual(self.pos()["exit_reason"], "take_profit")
        self.step(16, 2.50)
        self.assertEqual(self.sells()[-1][2], "SUBMITTED")             # targets rest 30 s
        self.step(15, 2.50)
        self.assertEqual(self.sells(), [("3.10", "3", "CANCELLED")])
        self.assertEqual(self.pos()["status"], "open")

    def test_long_chase_raises_an_alert(self):
        self.step(0, 1.20)
        for _ in range(3):
            with self.assertNoLogs("root", "CRITICAL"):
                self.step(16, 1.00)
        self.assertEqual(self.pos()["sizing"]["exit_alert"]["code"], "exit_unfilled")

    def test_a_lost_place_reply_stays_fenced_for_the_whole_session(self):
        def lost(path, params, body=None):
            if path == "orders/place":
                raise webull.WebullError("unavailable", 503)
            return self.broker(path, params, body)

        with patch.object(venues, "sandbox", lost):
            self.step(0, 1.20)
            self.assertEqual(self.rows("SELECT status FROM tickets"), [{"status": "unconfirmed"}])
            for _ in range(4):
                self.step(65, 1.20)
        self.assertEqual((self.pos()["status"], self.broker.orders), ("exiting", {}))
        self.assertEqual(self.pos()["sizing"]["exit_alert"]["code"], "exit_unconfirmed")
        # Unchanged holdings are no proof that it never filled, so the fence outlives the session.
        self.next_open()
        for _ in range(4):
            self.reread(61, 1.20)
        self.assertEqual((self.pos()["status"], self.broker.orders), ("exiting", {}))
        self.assertEqual(self.pos()["sizing"]["exit_alert"]["code"], "exit_unresolved")

    def next_open(self, bid=1.20):
        self.at = CLOCK.replace(hour=14, minute=31) + timedelta(days=1)
        self.reread(0, bid)

    def reread(self, seconds, bid=None, quotes=None):
        self.at += timedelta(seconds=seconds)
        venues.refresh(self.db, "live")
        self.step(0, bid, quotes)

    def lose_order(self, sold=0, held=5):
        """A 3-contract SELL that filled ``sold``, whose reply and every later report are lost, read from the next
        open on."""
        self.broker.shares[CODE] = (held, Decimal("2"))
        lost = []

        def broker(path, params, body=None):
            if path == "orders/place" and not lost:
                self.broker(path, params, body)
                [ref] = self.broker.orders
                if sold:
                    self.broker.fill(ref, sold, "1.20")
                lost.append(self.broker.orders.pop(ref))
                raise webull.WebullError("unavailable")
            return self.broker(path, params, body)

        with patch.object(venues, "sandbox", broker):
            self.step(0, 1.20)
        self.next_open()
        for _ in range(4):
            self.reread(61, 1.20)

    def test_a_lost_order_that_may_have_filled_is_never_sent_again(self):
        self.lose_order(sold=1)
        self.assertEqual((self.sells(), self.pos()["status"]), ([], "exiting"))
        self.assertEqual(self.pos()["sizing"]["exit_alert"]["code"], "exit_unresolved")

    def test_a_purchase_between_the_reads_cannot_hide_the_fill_of_a_lost_order(self):
        """The positions read returns 5, a purchase then fills and is already in the history read before PLACE."""
        self.broker.shares[CODE] = (5, Decimal("2"))
        phase = []

        def broker(path, params, body=None):
            if path == "assets/positions/list" and not phase:
                reply = self.broker(path, params, body)
                phase.append("bought")
                self.broker.orders["manual"] = self.order("manual", "BUY", 1)
                self.broker.fill("manual", 1, "2")
                return reply
            if path == "orders/place" and phase == ["bought"]:
                self.broker(path, params, body)
                [ref] = [ref for ref in self.broker.orders if ref != "manual"]
                self.broker.fill(ref, 1, "1.20")
                del self.broker.orders[ref]
                phase.append("lost")
                raise webull.WebullError("unavailable")
            return self.broker(path, params, body)

        with patch.object(venues, "sandbox", broker):
            self.step(0, 1.20)
            self.next_open()
            for _ in range(4):
                self.reread(61, 1.20)
        self.assertEqual((phase, self.broker.shares[CODE][0]), (["bought", "lost"], 5))
        self.assertIn("manual", self.broker.orders)                    # every later history reply shows the purchase
        self.assertEqual((self.sells(), self.pos()["status"]), ([], "exiting"))

    def order(self, ref, side, quantity, filled=0, status="SUBMITTED", price=None):
        return dict(client_order_id=ref, code=CODE, symbol="SPY", option_symbol=CODE, instrument_type="OPTION", side=side,
                    total_quantity=str(quantity), filled_quantity=str(filled), filled_price=price, filled_time_at=None,
                    place_time_at=None, limit_price="1.20", status=status)

    def test_a_reported_refusal_releases_a_lost_order_in_full(self):
        self.lose_order(sold=0)
        [ref] = self.rows("SELECT id FROM tickets")[0].values()
        self.broker.orders[ref] = self.order(ref, "SELL", 3, status="FAILED")
        for _ in range(2):
            self.reread(12, 1.20)
        self.assertEqual(self.sells()[-1][1:], ("3", "SUBMITTED"))

    def lose_part(self, bid):
        """Yesterday's SELL of 1 of 3 contracts was never answered. It is the morning after."""
        self.broker.shares[CODE] = (5, Decimal("2"))
        with transaction(self.db) as c:
            c.execute("INSERT INTO tickets VALUES ('lost','live',?,'SELL',1,'3','unconfirmed',?,NULL)",
                      (CODE, CLOCK.isoformat()))
            c.execute("""UPDATE automation_positions SET status='exiting', exit_ref='lost', exit_reason='take_profit',
                         exit_at=?""", (CLOCK.isoformat(),))
        self.next_open(bid)

    def test_the_proven_remainder_of_a_lost_partial_sell_stays_protected(self):
        self.lose_part(1.20)
        self.assertEqual(self.sells(), [("1.20", "2", "SUBMITTED")])   # 3 managed less the whole lost order
        self.assertEqual(self.pos()["sizing"]["exit_alert"]["code"], "exit_unresolved")
        self.assertEqual(self.rows("SELECT status FROM tickets WHERE id='lost'"), [{"status": "unconfirmed"}])
        self.broker.fill(list(self.broker.orders)[-1], 2, "1.20")
        for _ in range(3):
            self.reread(30, 1.20)
        # The rest is sold; the uncertain contract waits behind its own order instead of closing or being sold.
        self.assertEqual((len(self.sells()), self.pos()["status"], self.pos()["quantity"], self.pos()["exit_ref"]),
                         (1, "exiting", 1, "lost"))
        self.broker.orders["lost"] = self.order("lost", "SELL", 1, status="CANCELLED")
        self.reread(30, 1.20)
        self.assertEqual(self.sells()[-1][1:], ("1", "SUBMITTED"))

    def test_a_late_report_returns_unsold_units_of_a_lost_partial_sell(self):
        self.lose_part(2.0)
        self.assertEqual((self.pos()["status"], self.pos()["quantity"]), ("open", 2))
        self.broker.orders["lost"] = self.order("lost", "SELL", 1, status="CANCELLED")
        self.reread(30, 2.0)
        self.assertEqual((self.pos()["status"], self.pos()["quantity"]), ("open", 3))
        self.assertNotIn("exit_uncertain", self.pos()["sizing"])
        self.reread(5, 1.20)
        self.assertEqual(self.sells()[-1][1:], ("3", "SUBMITTED"))

    def late_end(self, status, **changes):
        self.lose_part(2.0)
        self.broker.orders["lost"] = dict(self.order("lost", "SELL", 1, status=status), **changes)
        del self.broker.orders["lost"]["filled_quantity"]
        self.reread(30, 2.0)
        return self.pos()["quantity"]

    def test_a_refusal_without_a_quantity_returns_the_units_of_a_lost_partial_sell(self):
        self.assertEqual(self.late_end("REJECTED"), 3)
        self.assertNotIn("exit_uncertain", self.pos()["sizing"])
        self.reread(5, 1.20)
        self.assertEqual(self.sells()[-1][1:], ("3", "SUBMITTED"))

    def test_an_end_that_may_hide_a_fill_keeps_the_units_fenced(self):
        self.assertEqual(self.late_end("CANCELLED"), 2)
        self.broker.orders["lost"]["status"] = "REJECTED"              # a refused order has no execution price
        self.broker.orders["lost"]["filled_price"] = "1.20"
        self.reread(30, 2.0)
        self.assertEqual((self.pos()["quantity"], len(self.pos()["sizing"]["exit_uncertain"])), (2, 1))
        with transaction(self.db) as c:                                # the ticket has ended, the question has not
            self.assertIn("SELL of 1", venues.lost_order_refusal(c, "live"))

    def refusal(self, symbol="AAPL"):
        with transaction(self.db) as c:
            return pa._entry_refusal(c, "live", symbol) or ""

    def test_a_lost_order_stops_new_entries_for_the_whole_book(self):
        self.assertNotIn("never reported", self.refusal())
        self.lose_order(sold=0)
        self.assertIn(f"SELL of 3 {CODE}", self.refusal())
        self.assertIn("never reported", self.refusal("QQQ"))
        with transaction(self.db) as c:                                # other portfolios are not affected
            self.assertIsNone(venues.lost_order_refusal(c, "other"))
        [ref] = self.rows("SELECT id FROM tickets")[0].values()
        self.assertIn(ref[:8], self.refusal())
        self.broker.orders[ref] = self.order(ref, "SELL", 3, status="CANCELLED")
        self.reread(30, 2.0)
        self.assertNotIn("never reported", self.refusal())

    def test_a_lost_part_stops_new_entries_but_not_protection(self):
        self.lose_part(1.20)
        self.assertIn(f"SELL of 1 {CODE}", self.refusal())
        self.assertEqual(self.sells(), [("1.20", "2", "SUBMITTED")])

    def test_a_lost_order_never_stops_the_exit_of_another_position(self):
        other = "SPY270115P00500000"
        self.lose_order(sold=0)
        self.broker.shares[other] = (2, Decimal("2.00"))
        with transaction(self.db) as c:
            pa._insert_position(c, pa._run(c, self.run_id), {"id": None, "symbol": "SPY"}, code=other, instrument="option",
                                venue="webull", quantity=2, entry_price=2, gates={}, sizing={},
                                plan=risk.build_exit_plan(2.0, stop_pct=0.35, expiry="2027-01-15"),
                                opened_at=self.at.isoformat())
        self.assertIn("never reported", self.refusal())
        self.reread(5, quotes={**quote(1.20, self.at), other: quote(1.20, self.at)[CODE]})
        self.assertEqual([(o["code"], o["total_quantity"]) for o in self.broker.orders.values()], [(other, "2")])

    def test_a_stop_written_off_without_a_report_counts_for_the_breaker(self):
        opened = CLOCK.replace(hour=14, minute=30, second=5) + timedelta(days=1)
        with transaction(self.db) as c:                                # another stop-out just after the next open
            c.execute("UPDATE automation_positions SET entry_strategy='sma'")
            c.execute("INSERT INTO standing_exit_fills VALUES ('x',?,'sma',?,'-10','5','stop_loss')",
                      (self.run_id, opened.isoformat()))
        self.lose_order(sold=3, held=3)
        self.assertEqual((self.pos()["status"], self.pos()["exit_reason"]), ("closed", "stop_loss"))
        self.assertEqual(self.rows("SELECT strategy FROM standing_forced_strategies"), [{"strategy": "sma"}])

    def test_an_order_still_being_sent_is_not_a_lost_order(self):
        seen = []
        self.place_during(lambda accepted: seen.append(self.refusal()))
        self.assertEqual(["never reported" in text for text in seen], [False, False])

    def test_a_lost_automated_buy_also_stops_new_entries(self):
        with transaction(self.db) as c:
            c.execute("""INSERT INTO paper_automation_jobs (id,run_id,book,symbol,strategy,interval,candle,cutoff,status)
                         VALUES ('job',?,'live','QQQ','sma','1m','x',?,'submitted')""", (self.run_id, CLOCK.isoformat()))
            c.execute("INSERT INTO tickets VALUES ('buy','live','QQQ','BUY',1,'5','unconfirmed',?,'job')", (CLOCK.isoformat(),))
        self.assertIn("BUY of 1 QQQ", self.refusal())

    def test_a_position_back_behind_its_lost_sell_uses_the_same_outcome_rule(self):
        self.lose_part(1.20)
        [rest] = self.broker.orders
        self.broker.shares[CODE] = (4, Decimal("2"))                   # the lost order did sell 1 of the 5
        self.broker.fill(rest, 2, "1.20")
        self.reread(5, 1.20)
        self.assertEqual((self.pos()["exit_ref"], self.pos()["quantity"]), ("lost", 1))
        self.broker.orders["lost"] = self.order("lost", "SELL", 1, status="FAILED", price="1.20")
        del self.broker.orders["lost"]["filled_quantity"]
        for delay in (5, 12, 12, 200):
            self.reread(delay, 1.20)
        self.assertEqual(len(self.sells()), 2)
        self.assertEqual((self.pos()["status"], self.pos()["exit_ref"]), ("exiting", "lost"))
        self.assertIn("SELL of 1", self.refusal())
        self.broker.orders["lost"]["filled_quantity"] = "1"
        self.reread(30, 1.20)
        self.assertEqual((self.pos()["status"], len(self.sells())), ("closed", 2))
        self.assertNotIn("never reported", self.refusal())

    def test_an_uncertain_order_is_still_asked_for_when_history_omits_it(self):
        self.assertEqual(self.late_end("CANCELLED"), 2)
        self.broker.orders["lost"]["filled_quantity"] = "0"
        with transaction(self.db) as c:                                # even behind a ticket that says it is over
            c.execute("UPDATE tickets SET status='cancelled' WHERE id='lost'")

        def broker(path, params, body=None):
            return {"data": []} if path == "orders/historical-orders/list" else self.broker(path, params, body)

        with patch.object(venues, "sandbox", broker):
            self.reread(30, 2.0)
        self.assertEqual(self.pos()["quantity"], 3)
        self.assertNotIn("never reported", self.refusal())

    def lost_buy(self, quantity=4, held=1):
        with transaction(self.db) as c:
            c.execute("""UPDATE automation_positions SET status='pending', opened_at=NULL, entry_ref='buy', quantity=?,
                         sizing=json_set(sizing,'$.entry_price_pending',json('true'))""", (quantity,))
            c.execute("""INSERT INTO paper_automation_jobs (id,run_id,book,symbol,strategy,interval,candle,cutoff,status)
                         VALUES ('job',?,'live','SPY','sma','1m','x',?,'submitted')""", (self.run_id, self.at.isoformat()))
            c.execute("INSERT INTO tickets VALUES ('buy','live',?,'BUY',?,'2','unconfirmed',?,'job')",
                      (CODE, quantity, self.at.isoformat()))
        self.broker.shares[CODE] = (held, Decimal("2"))
        self.broker.orders["buy"] = self.order("buy", "BUY", quantity, status="CANCELLED", price="2.00")
        del self.broker.orders["buy"]["filled_quantity"]
        self.reread(5, 2.0)

    def test_a_lost_buy_that_ends_without_a_quantity_keeps_its_protection_and_the_fence(self):
        self.lost_buy()
        for _ in range(3):
            self.assertEqual(self.pos()["status"], "pending")
            self.assertIn("BUY of 4", self.refusal())
            self.reread(30, 2.0)
        self.assertEqual(self.broker.paths("orders/cancel"), [])        # it is over; only its result is missing
        self.broker.orders["buy"]["filled_quantity"] = "1"
        self.reread(30, 2.0)
        self.assertEqual((self.pos()["status"], self.pos()["quantity"]), ("open", 1))
        self.assertNotIn("never reported", self.refusal())
        self.step(5, 1.20)
        self.assertEqual(self.sells()[-1][1:], ("1", "SUBMITTED"))

    def test_a_lost_buy_that_never_filled_releases_its_reservation(self):
        self.lost_buy(held=0)
        self.broker.orders["buy"].update(filled_quantity="0", filled_price=None)
        self.reread(30, 2.0)
        self.assertEqual(self.pos()["status"], "cancelled")
        self.assertNotIn("never reported", self.refusal())

    def test_a_part_filled_buy_that_ends_without_a_quantity_keeps_the_fence(self):
        self.lost_buy()
        self.broker.orders["buy"].update(status="PARTIAL_FILLED", filled_quantity="1")
        self.reread(5, 2.0)
        self.assertEqual((self.pos()["status"], self.pos()["quantity"]), ("open", 1))
        self.broker.orders["buy"].update(status="FAILED", filled_price=None)
        del self.broker.orders["buy"]["filled_quantity"]
        self.reread(30, 2.0)
        self.assertIn("BUY of 4", self.refusal())                       # 1 was seen filled, so it was not refused
        self.broker.orders["buy"]["filled_quantity"] = "3"
        self.reread(30, 2.0)
        self.assertEqual(self.pos()["quantity"], 3)
        self.assertNotIn("never reported", self.refusal())

    def test_the_rest_is_protected_as_soon_as_a_part_sale_ends_without_a_quantity(self):
        with transaction(self.db) as c:
            c.execute("INSERT INTO tickets VALUES ('part','live',?,'SELL',1,'3','submitted',?,NULL)", (CODE, CLOCK.isoformat()))
            c.execute("""UPDATE automation_positions SET status='exiting', exit_ref='part', exit_reason='take_profit',
                         exit_at=?""", (CLOCK.isoformat(),))
        self.broker.orders["part"] = self.order("part", "SELL", 1, status="EXPIRED")
        del self.broker.orders["part"]["filled_quantity"]
        self.reread(5, 1.20)
        self.step(5, 1.20)
        self.assertEqual(self.sells()[-1][1:], ("2", "SUBMITTED"))
        self.assertEqual(len(self.pos()["sizing"]["exit_uncertain"]), 1)

    def test_a_refusal_after_a_seen_fill_is_not_a_refusal(self):
        self.step(0, 1.20)
        [ref] = self.broker.orders
        self.broker.fill(ref, 1, "1.20")
        self.step(5, 1.20)
        self.broker.orders[ref].update(status="FAILED", filled_price=None)
        del self.broker.orders[ref]["filled_quantity"]
        self.step(5, 1.20)
        self.step(30, 1.20)
        self.assertEqual((len(self.sells()), self.pos()["status"], self.pos()["quantity"]), (1, "exiting", 3))
        self.broker.orders[ref]["filled_quantity"] = "1"
        self.step(15, 1.20)
        self.assertEqual((self.sells()[-1][1:], self.pos()["quantity"]), (("2", "SUBMITTED"), 2))

    def bare(self, ref, quantity, status, **changes):
        """Webull's report of ``ref`` from now on, without a filled quantity."""
        self.broker.orders[ref] = dict(self.order(ref, "SELL", quantity, status=status), **changes)
        if "filled_quantity" not in changes:
            del self.broker.orders[ref]["filled_quantity"]

    def part_sale(self, filled=1):
        """A SELL of 2 of the 3 managed contracts, reported with ``filled`` of them sold so far."""
        self.broker.shares[CODE] = (5, Decimal("2"))
        with transaction(self.db) as c:
            c.execute("INSERT INTO tickets VALUES ('part','live',?,'SELL',2,'1.50','submitted',?,NULL)", (CODE, CLOCK.isoformat()))
            c.execute("""UPDATE automation_positions SET status='exiting', exit_ref='part', exit_reason='stop_loss',
                         exit_at=?""", (CLOCK.isoformat(),))
        if filled:
            self.broker.orders["part"] = self.order("part", "SELL", 2, filled, "PARTIAL_FILLED", "1.50")
            self.reread(5, 1.50)
            self.assertEqual(self.pos()["sizing"]["exit_fill"]["quantity"], filled)

    def behind_part_sale(self):
        """The third contract is sold by its own order, so the position waits behind the part sale again."""
        rest = self.pos()["exit_ref"]
        self.assertNotEqual(rest, "part")
        self.broker.fill(rest, 1, "1.20")
        self.reread(5, 1.20)
        self.assertEqual((self.pos()["status"], self.pos()["exit_ref"], self.pos()["quantity"]), ("exiting", "part", 2))

    def assert_no_new_sell(self):
        sent = len(self.sells())
        for delay in (5, 12, 12, 30):
            self.reread(delay, 1.20)
        self.assertEqual((len(self.sells()), self.pos()["exit_ref"]), (sent, "part"))
        self.assertEqual(self.rows("SELECT status FROM tickets WHERE id='part'"), [{"status": "uncertain"}])

    def test_a_position_back_behind_its_sell_remembers_the_fill_it_saw(self):
        self.part_sale()
        self.bare("part", 2, "CANCELLED")
        self.reread(5, 1.20)
        self.behind_part_sale()
        self.bare("part", 2, "FAILED")
        self.assert_no_new_sell()
        self.broker.orders["part"]["filled_quantity"] = "1"
        self.reread(30, 1.20)
        self.assertEqual(self.pos()["quantity"], 1)
        self.assertEqual(self.sells()[-1][1:], ("1", "SUBMITTED"))

    def test_a_fill_first_seen_while_the_sell_was_set_aside_is_remembered(self):
        self.part_sale(filled=0)
        self.bare("part", 2, "CANCELLED")
        self.reread(5, 1.20)
        self.assertNotIn("seen", self.pos()["sizing"]["exit_uncertain"][0])
        self.bare("part", 2, "FILLED", filled_quantity="1", filled_price="1.50")     # contradicts itself, but 1 did fill
        self.reread(5, 1.20)
        self.assertEqual(self.pos()["sizing"]["exit_uncertain"][0]["seen"], 1)
        self.behind_part_sale()
        self.bare("part", 2, "FAILED")
        self.assert_no_new_sell()

    def test_the_rest_is_protected_when_a_refusal_contradicts_a_seen_fill(self):
        self.part_sale()
        self.bare("part", 2, "FAILED")
        self.reread(5, 1.20)
        self.reread(5, 1.20)
        self.assertEqual([sale["seen"] for sale in self.pos()["sizing"]["exit_uncertain"]], [1])
        self.assertEqual(self.sells()[-1][1:], ("1", "SUBMITTED"))

    def test_the_rest_is_protected_when_a_short_fill_omits_the_order_size(self):
        self.part_sale(filled=0)
        self.bare("part", 2, "FILLED", filled_quantity="1", filled_price="1.50")
        del self.broker.orders["part"]["total_quantity"]
        self.reread(5, 1.20)
        self.reread(5, 1.20)
        self.assertEqual(len(self.pos()["sizing"]["exit_uncertain"]), 1)
        self.assertEqual([(o["total_quantity"], o["status"]) for ref, o in self.broker.orders.items() if ref != "part"],
                         [("1", "SUBMITTED")])

    def test_a_written_off_part_sale_is_judged_by_its_own_size(self):
        self.part_sale(filled=0)
        with transaction(self.db) as c:                                # 3 were managed, the order was for 2
            c.execute("UPDATE automation_positions SET status='closed', closed_at=?", (self.at.isoformat(),))
            pa.write_off_unanswered(c, self.pos()["id"])
            pa.settle_late_reports(c, "live", [dict(ref="part", side="SELL", status="filled", filled_qty="2", price="1.50")])
        self.assertEqual([Decimal(r["realized"]) for r in self.rows("SELECT realized FROM standing_exit_fills")], [-100])

    def test_the_tracker_finds_open_buys_by_index(self):
        def plans():
            seen = []
            real = pa._reader

            def reader(db):
                opened = real(db)
                opened.thing.set_trace_callback(seen.append)
                return opened

            with patch.object(pa, "_reader", reader):
                venues.track_orders(self.db, self.at)
            [entries] = {sql for sql in seen if "'pending' AS status" in sql}
            return [row["detail"] for row in self.rows("EXPLAIN QUERY PLAN " + entries)]

        with transaction(self.db) as c:
            c.executemany("INSERT INTO tickets VALUES (?,'live','SPY','BUY',1,'10','filled',?,?)",
                          [(f"h{n}", CLOCK.isoformat(), f"hj{n}") for n in range(500)])
        for analyzed in (False, True):
            if analyzed:
                with transaction(self.db) as c:
                    c.execute("ANALYZE")
            plan = plans()
            self.assertTrue(any("SEARCH t USING INDEX tickets_unresolved_automated_buys (book=?" in step for step in plan), plan)

    def test_the_blotter_shows_an_uncertain_order_as_uncertain(self):
        with transaction(self.db) as c:
            c.executemany("INSERT INTO tickets VALUES (?,'live',?,'SELL',1,'1.50','submitted',?,NULL)",
                          [("bare", CODE, CLOCK.isoformat()), ("done", CODE, CLOCK.isoformat())])
        self.bare("bare", 1, "CANCELLED", limit_price="1.50")
        self.broker.orders["done"] = self.order("done", "SELL", 1, status="CANCELLED")
        self.reread(5, 2.0)

        def shown():
            page = {"id": "live", "position_details": []}
            with transaction(self.db) as c:
                venues.decorate(c, page)
            return sorted(ticket["status"] for ticket in page["tickets"])

        self.assertEqual(shown(), ["cancelled", "uncertain"])
        self.broker.orders["bare"]["filled_quantity"] = "0"
        self.reread(30, 2.0)
        self.assertEqual(shown(), ["cancelled", "cancelled"])

    def test_a_written_off_sell_with_a_price_but_no_quantity_stays_unbooked(self):
        self.lose_order(sold=3, held=3)
        [ref] = self.rows("SELECT id FROM tickets")[0].values()
        self.assertEqual(self.pos()["status"], "closed")
        self.broker.orders[ref] = self.order(ref, "SELL", 3, status="CANCELLED", price="1.20")
        del self.broker.orders[ref]["filled_quantity"]
        self.reread(30, 1.20)
        self.assertEqual(self.rows("SELECT realized FROM standing_exit_fills"), [])
        self.assertNotIn("never reported", self.refusal())              # the account holds nothing, so nothing is at risk
        self.broker.orders[ref]["filled_quantity"] = "2"
        self.reread(30, 1.20)
        self.assertEqual([Decimal(r["realized"]) for r in self.rows("SELECT realized FROM standing_exit_fills")], [-160])

    def test_an_uncertain_order_is_read_less_often_as_it_ages(self):
        ref = self.ended(1, stated=False)
        self.step(200, 1.10)
        self.broker.calls.clear()
        for _ in range(12):
            self.step(5, 1.10)
        self.assertEqual([call[1]["client_order_id"] for call in self.broker.paths("orders/get")], [ref] * 4)
        self.assertEqual(self.broker.paths("orders/cancel"), [])

    def test_a_manual_sell_that_ends_without_a_quantity_holds_the_protective_check(self):
        with transaction(self.db) as c:
            c.execute("INSERT INTO tickets VALUES ('hand','live',?,'SELL',1,'2','submitted',?,NULL)", (CODE, CLOCK.isoformat()))
        self.broker.orders["hand"] = self.order("hand", "SELL", 1, status="CANCELLED")
        del self.broker.orders["hand"]["filled_quantity"]
        self.reread(5, 1.20)
        self.assertEqual(len(self.sells()), 1)
        self.assertIn("SELL of 1", self.refusal())
        self.broker.orders["hand"]["filled_quantity"] = "0"
        self.reread(30, 1.20)
        self.assertEqual(self.sells()[-1][1:], ("3", "SUBMITTED"))

    def test_a_late_report_books_the_sale_of_a_lost_partial_sell(self):
        self.lose_part(2.0)
        self.broker.orders["lost"] = self.order("lost", "SELL", 1, filled=1, status="FILLED", price="3.00")
        self.reread(30, 2.0)
        self.assertEqual((self.pos()["status"], self.pos()["quantity"]), ("open", 2))
        self.assertEqual([Decimal(x["realized"]) for x in self.rows("SELECT realized FROM standing_exit_fills")], [100])

    def test_a_lost_order_with_nothing_left_in_the_account_ends_the_position(self):
        self.lose_order(sold=3, held=3)
        self.assertEqual((self.sells(), self.pos()["status"], self.pos()["exit_price"]), ([], "closed", None))
        self.assertEqual(self.rows("SELECT status FROM tickets"), [{"status": "expired"}])

    def test_a_late_execution_report_settles_a_lost_order(self):
        self.lose_order(sold=1)
        [ref] = self.rows("SELECT id FROM tickets")[0].values()
        self.broker.orders[ref] = self.order(ref, "SELL", 3, filled=1, status="CANCELLED", price="1.20")
        self.reread(30, 1.20)
        self.assertEqual((self.sells()[-1][1:], self.pos()["quantity"]), (("2", "SUBMITTED"), 2))

    def place_during(self, before):
        """Run ``before(accepted)`` inside the first PLACE request, before and after the broker accepts it."""
        placed = []

        def slow(path, params, body=None):
            if path != "orders/place" or placed:
                return self.broker(path, params, body)
            placed.append(True)
            before(False)
            reply = self.broker(path, params, body)
            before(True)
            return reply

        with patch.object(venues, "sandbox", slow):
            self.step(0, 1.20)

    def test_a_place_still_in_flight_keeps_its_fence_even_on_the_next_day(self):
        def tomorrow(accepted):
            if not accepted:
                self.at = CLOCK.replace(hour=14, minute=31) + timedelta(days=1)
                self.step(0, 1.20)

        self.place_during(tomorrow)
        self.assertEqual([s[2] for s in self.sells()], ["SUBMITTED"])

    def test_an_order_accepted_before_a_late_reply_is_the_only_live_sell(self):
        def late(accepted):
            if not accepted:
                return
            real = self.broker.orders.copy()
            self.broker.orders.clear()                                 # the first reads do not show it yet
            self.step(65, 1.20)
            self.broker.orders.update(real)

        self.place_during(late)
        self.assertEqual([s[2] for s in self.sells()], ["SUBMITTED"])

    def test_an_unsent_or_refused_place_is_retried_at_once(self):
        for error in (webull.WebullError("unavailable", sent=False), webull.WebullError("limited", 429)):
            self.broker.fail["orders/place"] = [error]
            self.step(12, 1.20)
            self.assertEqual(self.pos()["status"], "open")
        self.step(12, 1.20)
        self.assertEqual(self.sells(), [("1.20", "3", "SUBMITTED")])

    def test_a_first_rejection_keeps_the_stop_after_a_bounce(self):
        self.broker.fail["orders/place"] = [webull.WebullError("invalid", 400)]
        self.step(0, 1.20)
        self.step(12, quotes={})                                       # no live price: it waits, still latched
        self.assertEqual((self.sells(), self.pos()["exit_attempts"]), ([], 1))
        self.step(12, 1.60)
        self.assertEqual((self.sells(), self.pos()["exit_reason"]), ([("1.60", "3", "SUBMITTED")], "stop_loss"))

    def test_a_refused_target_is_not_latched(self):
        self.broker.fail["orders/place"] = [webull.WebullError("invalid", 400)]
        self.step(0, 3.10)
        self.step(12, 2.50)
        self.assertEqual((self.sells(), self.pos()["status"]), ([], "open"))

    def ended(self, sold, stated):
        """A 3-contract managed stop beside 2 manual contracts, cancelled after ``sold`` filled unseen."""
        self.broker.shares[CODE] = (5, Decimal("2"))
        self.step(0, 1.20)
        [ref] = self.broker.orders
        if sold:
            self.broker.fill(ref, sold, "1.20")
        if not stated:
            del self.broker.orders[ref]["filled_quantity"]
        self.step(16, 1.10)
        return ref

    def test_a_cancel_without_a_filled_quantity_sells_nothing_until_it_is_known(self):
        ref = self.ended(1, stated=False)
        self.step(60, 1.10)
        self.assertEqual(len(self.sells()), 1)
        self.assertEqual((self.pos()["status"], self.pos()["exit_ref"]), ("exiting", ref))
        self.assertEqual(self.pos()["sizing"]["exit_alert"]["code"], "exit_unresolved")
        self.broker.orders[ref]["filled_quantity"] = "1"
        self.step(5, 1.10)
        self.assertEqual((self.sells()[-1][1:], self.pos()["quantity"]), (("2", "SUBMITTED"), 2))

    def test_a_cancel_that_states_zero_sells_the_full_quantity(self):
        self.ended(0, stated=True)
        self.assertEqual(self.sells()[-1][1:], ("3", "SUBMITTED"))

    def test_a_fill_without_a_quantity_books_the_execution_price(self):
        self.step(0, 1.20)
        [ref] = self.broker.orders
        self.broker.fill(ref, 3, "1.25")
        del self.broker.orders[ref]["filled_quantity"]
        self.step(5, 1.25)
        self.assertEqual((self.pos()["status"], self.pos()["exit_price"]), ("closed", "1.25"))
        self.assertEqual([Decimal(r["realized"]) for r in self.rows("SELECT realized FROM standing_exit_fills")], [-225])

    def test_a_fill_without_a_price_never_books_the_limit(self):
        self.step(0, 1.20)
        [ref] = self.broker.orders
        self.broker.fill(ref, 3, "1.25")
        self.broker.orders[ref]["filled_price"] = None
        self.step(5, 1.25)
        self.assertEqual(self.pos()["status"], "exiting")              # the price may still arrive
        self.step(120, 1.25)
        self.assertEqual((self.pos()["status"], self.pos()["exit_price"]), ("closed", None))
        self.assertEqual(self.rows("SELECT realized FROM standing_exit_fills"), [])

    def test_a_known_partial_without_a_price_reroutes_the_rest_and_is_priced_later(self):
        self.step(0, 1.20)
        [ref] = self.broker.orders
        self.broker.fill(ref, 1, "1.20")
        self.broker.orders[ref]["filled_price"] = None
        self.step(16, 0.90)
        self.assertEqual(self.sells()[-1][1:], ("2", "SUBMITTED"))
        self.assertEqual(self.rows("SELECT realized FROM standing_exit_fills"), [])
        self.broker.fill(list(self.broker.orders)[-1], 2, "0.90")
        self.step(5, 0.90)
        self.assertEqual(self.pos()["status"], "closed")
        self.broker.orders[ref]["filled_price"] = "1.20"               # the first execution price arrives last
        for _ in range(2):
            venues.refresh(self.db, "live")
        self.assertEqual(sorted(Decimal(r["realized"]) for r in self.rows("SELECT realized FROM standing_exit_fills")),
                         [-220, -80])
        self.assertEqual((self.pos()["exit_price"], self.pos()["sizing"].get("exit_unpriced")), ("0.90", None))

    def test_a_late_price_uses_the_basis_of_its_own_sale(self):
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET entry_ref='buy', sizing=json_set(sizing,'$.entry_filled_qty',3)")
            c.execute("INSERT INTO tickets VALUES ('buy','live',?,'BUY',4,'2.5','partially_filled',?,NULL)",
                      (CODE, CLOCK.isoformat()))
        self.step(0, 1.20)
        [ref] = self.broker.orders
        self.broker.fill(ref, 1, "1.20")
        self.broker.orders[ref]["filled_price"] = None
        self.step(16, 1.00)
        with transaction(self.db) as c:                                # a later entry fill raises the remaining basis
            pa.reconcile_entry_fill(c, dict(ref="buy", side="BUY", status="filled", filled_qty="4", price="2.5"))
        self.assertGreater(Decimal(self.pos()["entry_price"]), 2)
        self.broker.orders[ref]["filled_price"] = "1.20"
        venues.refresh(self.db, "live")
        [fill] = self.rows("SELECT realized, risk FROM standing_exit_fills")
        self.assertEqual(Decimal(fill["realized"]), -80)
        self.assertAlmostEqual(float(fill["risk"]), 70)                # 35% of $2.00, one contract

    def pending_entry(self, quantity):
        with transaction(self.db) as c:
            c.execute("""UPDATE automation_positions SET entry_ref='buy', entry_strategy='sma',
                         sizing=json_set(sizing,'$.entry_filled_qty',3,'$.entry_price_pending',json('true'))""")
            c.execute("INSERT INTO tickets VALUES ('buy','live',?,'BUY',?,'2.5','filled',?,NULL)",
                      (CODE, quantity, CLOCK.isoformat()))

    def report_entry(self, filled, price):
        with transaction(self.db) as c:
            pa.reconcile_entry_fill(c, dict(ref="buy", side="BUY", status="filled", filled_qty=str(filled), price=price))
        venues.refresh(self.db, "live")
        return sorted(Decimal(r["realized"]) for r in self.rows("SELECT realized FROM standing_exit_fills"))

    def test_a_late_entry_average_prices_a_finished_sale(self):
        self.pending_entry(3)
        self.step(0, 1.20)
        self.broker.fill(list(self.broker.orders)[0], 3, "1.20")
        self.step(5, 1.20)
        self.assertEqual((self.pos()["status"], self.pos()["sizing"]["exit_unpriced"][0]["entry"]), ("closed", None))
        self.assertEqual(self.report_entry(3, "2"), [-240])
        self.assertEqual((self.pos()["status"], self.pos()["entry_price"]), ("closed", "2"))
        self.assertNotIn("exit_unpriced", self.pos()["sizing"])

    def test_a_late_entry_average_prices_a_part_and_the_rest(self):
        self.pending_entry(3)
        self.step(0, 1.20)
        self.broker.fill(list(self.broker.orders)[0], 1, "1.20")
        self.step(16, 1.00)
        self.assertEqual(self.report_entry(3, "2"), [-80])
        self.assertEqual(Decimal(self.pos()["entry_price"]), 2)
        self.broker.fill(list(self.broker.orders)[-1], 2, "1.00")
        self.step(5, 1.00)
        self.assertEqual(self.report_entry(3, "2"), [-200, -80])

    def test_the_order_average_prices_an_early_sale_and_units_bought_later_alike(self):
        self.pending_entry(4)
        self.step(0, 1.20)
        self.broker.fill(list(self.broker.orders)[0], 1, "1.20")
        self.step(16, 1.00)
        self.assertEqual(self.report_entry(4, "2.5"), [-130])
        self.assertEqual((self.pos()["quantity"], Decimal(self.pos()["entry_price"])), (3, Decimal("2.5")))
        self.assertEqual(Decimal(self.pos()["sizing"]["entry_disposed_basis"]), Decimal("2.5"))

    def test_a_late_average_leaves_the_known_cost_of_an_earlier_sale_alone(self):
        self.pending_entry(3)
        with transaction(self.db) as c:                                # 1 of 2 sold at a known $1.90, then 1 more bought
            c.execute("""UPDATE automation_positions SET quantity=2,
                         sizing=json_set(sizing,'$.entry_disposed_basis','1.90','$.entry_reported_average','1.90')""")
        self.step(0, 1.20)
        self.broker.fill(list(self.broker.orders)[0], 1, "1.20")
        self.step(16, 1.00)
        self.assertEqual(self.report_entry(3, "2"), [-85])             # (3 x 2.00 - 1.90) / 2 = 2.05 each
        self.assertEqual(Decimal(self.pos()["entry_price"]), Decimal("2.05"))
        self.assertEqual(Decimal(self.pos()["sizing"]["entry_disposed_basis"]), Decimal("3.95"))

    def test_a_sale_waiting_for_its_basis_keeps_the_price_it_sold_at(self):
        self.pending_entry(3)
        self.step(0, 1.20)
        self.broker.fill(list(self.broker.orders)[0], 3, "1.20")
        self.step(5, 1.20)
        self.broker.orders.clear()                                     # the sale has left Webull's recent history
        self.assertEqual(self.report_entry(3, "2"), [-240])

    def test_a_pending_profitable_part_never_trips_the_stop_breaker_for_good(self):
        from backend import standing
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET entry_strategy='sma'")
            standing.record_exit(c, dict(id="other", entry_price="2", quantity=1, instrument="option", exit_order=None,
                                         exit_ref="first-stop", exit_plan='{"stop_loss":1.3}', run=self.run_id,
                                         entry_strategy="sma", exit_reason="stop_loss"), 1, 1, self.at)
        self.step(0, 1.20)
        [ref] = self.broker.orders
        self.broker.fill(ref, 1, "5.00")
        self.broker.orders[ref]["filled_price"] = None
        self.step(16, 1.0)
        self.broker.fill(list(self.broker.orders)[-1], 2, "1.50")
        self.step(5, 1.5)
        self.assertEqual((self.pos()["status"], len(self.pos()["sizing"]["exit_unpriced"])), ("closed", 1))
        # Unknown counts as a stop-out until the price arrives.
        self.assertEqual(self.rows("SELECT strategy FROM standing_forced_strategies"), [{"strategy": "sma"}])
        self.broker.orders[ref]["filled_price"] = "5.00"
        venues.refresh(self.db, "live")
        self.assertEqual(Decimal(self.pos()["sizing"]["exit_realized"]), 200)
        self.assertEqual(self.rows("SELECT strategy FROM standing_forced_strategies"), [])

    def test_a_close_without_a_price_takes_it_when_it_arrives(self):
        self.step(0, 1.20)
        [ref] = self.broker.orders
        self.broker.fill(ref, 3, "1.25")
        self.broker.orders[ref]["filled_price"] = None
        self.step(5, 1.25)
        self.step(120, 1.25)
        self.assertEqual((self.pos()["status"], self.pos()["exit_price"]), ("closed", None))
        self.broker.orders[ref]["filled_price"] = "1.25"
        venues.refresh(self.db, "live")
        self.assertEqual(self.pos()["exit_price"], "1.25")
        self.assertEqual([Decimal(r["realized"]) for r in self.rows("SELECT realized FROM standing_exit_fills")], [-225])

    def test_a_corrected_average_replaces_the_old_one_but_an_older_read_does_not(self):
        self.step(0, 1.20)
        [ref] = self.broker.orders
        self.broker.fill(ref, 1, "1.20")
        self.step(5, 1.20)
        self.broker.orders[ref]["filled_price"] = "1.25"
        venues.check_order(self.db, "live", ref)
        with transaction(self.db) as c:
            pa.reconcile_exit_fill(c, dict(ref=ref, side="SELL", status="partially_filled", filled_qty="1", price="1.20",
                                           read_at=CLOCK.isoformat()))
        self.step(12, 1.20)
        self.assertEqual([Decimal(r["realized"]) for r in self.rows("SELECT realized FROM standing_exit_fills")], [-75])

    def test_manual_buys_are_never_cancelled_by_the_tracker(self):
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET status='pending', entry_ref='buy' WHERE id=?", (self.row["id"],))
            c.execute("INSERT INTO tickets VALUES ('buy','live',?,'BUY',3,'2','submitted',?,NULL)",
                      (CODE, CLOCK.isoformat()))
        self.step(600, 2.0)
        self.assertEqual(self.broker.paths("orders/cancel"), [])


class TrackingTests(WebullExitCase):
    def test_entry_fill_is_protected_between_full_polls(self):
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET status='pending', opened_at=NULL, entry_ref='buy' WHERE id=?",
                      (self.row["id"],))
            c.execute("""INSERT INTO paper_automation_jobs (id,run_id,book,symbol,strategy,interval,candle,cutoff,status)
                         VALUES ('job',?,'live','SPY','sma','1m','x',?,'submitted')""", (self.run_id, CLOCK.isoformat()))
            c.execute("INSERT INTO tickets VALUES ('buy','live',?,'BUY',3,'2','submitted',?,'job')",
                      (CODE, CLOCK.isoformat()))
        self.broker.orders["buy"] = dict(client_order_id="buy", code=CODE, symbol="SPY", option_symbol=CODE,
                                         instrument_type="OPTION", side="BUY", total_quantity="3", filled_quantity="3",
                                         filled_price="2.00", filled_time_at=CLOCK.isoformat(), place_time_at=None,
                                         status="FILLED")
        venues.track_orders(self.db, CLOCK)
        self.assertEqual((self.pos()["status"], self.pos()["entry_price"]), ("open", "2.00"))
        self.assertEqual({call[0] for call in self.broker.calls}, {"accounts/list", "orders/get"})

    def test_a_slow_webull_submission_does_not_hold_up_other_exits(self):
        queued = []
        self.at += timedelta(seconds=5)
        events = pa.monitor_exits(self.db, now=self.at, option_quotes=lambda codes: quote(1.2, self.at),
                                  dispatch=queued.append)
        self.assertEqual(events, [(self.row["id"], "stop_loss", "submitting")])
        self.assertEqual((self.pos()["status"], self.broker.orders), ("exiting", {}))
        queued.pop()()
        self.assertEqual(self.sells(), [("1.20", "3", "SUBMITTED")])

    def test_webull_exits_wait_for_the_regular_session(self):
        self.at = CLOCK.replace(day=21, hour=13)                       # 08:00 ET on the flatten day
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET exit_reason='signal_reversal'")
        self.step(0, 1.2)
        self.assertEqual((self.pos()["status"], self.broker.orders), ("open", {}))
        self.step(5400, 1.2)
        self.assertEqual(len(self.broker.orders), 1)

    def failed(self, reason="max_hold"):
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET status='error', exit_reason=?, exit_attempts=10, exit_at=?",
                      (reason, CLOCK.isoformat()))

    def read(self, seconds):
        self.at += timedelta(seconds=seconds)
        venues.refresh(self.db, "live")
        pa.monitor_exits(self.db, now=self.at, option_quotes=lambda codes: {})

    def test_sold_elsewhere_closes_an_error_position_once_reads_agree(self):
        self.failed()
        self.broker.shares.clear()
        for _ in range(2):
            self.read(61)
            self.assertNotEqual(self.pos()["status"], "closed")
            with transaction(self.db) as c:                            # each refused retry returns it to error
                c.execute("UPDATE automation_positions SET status='error', exit_attempts=10")
        self.read(61)
        self.assertEqual((self.pos()["status"], self.pos()["exit_reason"]), ("closed", "position_closed"))

    def test_one_empty_positions_read_never_drops_a_held_position(self):
        self.failed("stop_loss")
        held, self.broker.shares = self.broker.shares, {}
        self.read(5)
        self.read(5)
        self.assertEqual(self.pos()["sizing"]["exit_reads"]["reads"], 2)
        self.broker.shares = held
        self.read(200)                                                 # still held: the evidence starts over
        self.assertNotIn("exit_reads", self.pos()["sizing"])
        self.assertNotEqual(self.pos()["status"], "closed")

    def test_a_refresh_that_read_positions_before_the_failure_proves_nothing(self):
        self.broker.shares = {}
        def slow(path, params, body=None):
            if path == "orders/open-orders/list":                      # the exit fails while this refresh is running
                self.at += timedelta(seconds=5)
                with transaction(self.db) as c:
                    c.execute("UPDATE automation_positions SET status='error', exit_reason='stop_loss', "
                              "exit_attempts=10, exit_at=?", (self.at.isoformat(),))
                self.at += timedelta(seconds=5)
            return self.broker(path, params, body)

        with patch.object(venues, "sandbox", slow):
            venues.refresh(self.db, "live")
        pa.monitor_exits(self.db, now=self.at, option_quotes=lambda codes: {})
        self.assertNotIn("exit_reads", self.pos()["sizing"])

    def undercount(self, path, params, body=None):
        reply = self.broker(path, params, body)
        return [dict(reply[0], quantity="2")] if path == "assets/positions/list" else reply

    def test_one_undercounted_read_never_shrinks_protection(self):
        self.failed("signal_reversal")
        self.at += timedelta(seconds=31)
        with patch.object(venues, "sandbox", self.undercount):
            venues.refresh(self.db, "live")
        self.step(0, 1.2)
        self.assertEqual((self.sells(), self.pos()["quantity"]), ([("1.20", "3", "SUBMITTED")], 3))

    def test_a_smaller_holding_is_retried_at_its_real_size_once_reads_agree(self):
        self.broker.shares[CODE] = (2, Decimal("2"))
        self.failed("signal_reversal")
        for _ in range(3):
            self.assertEqual((self.sells(), self.pos()["quantity"]), ([], 3))     # the broker refuses more than is held
            self.at += timedelta(seconds=61)
            venues.refresh(self.db, "live")
            self.step(0, 1.2)
            if not self.sells():
                with transaction(self.db) as c:
                    c.execute("UPDATE automation_positions SET status='error', exit_attempts=10")
        self.assertEqual((self.sells(), self.pos()["quantity"]), ([("1.20", "2", "SUBMITTED")], 2))

    def test_scattered_undercounts_are_not_agreement(self):
        self.failed("stop_loss")
        for _ in range(3):
            self.at += timedelta(seconds=400)
            with patch.object(venues, "sandbox", self.undercount):
                venues.refresh(self.db, "live")
            pa.monitor_exits(self.db, now=self.at, option_quotes=lambda codes: {})
            with transaction(self.db) as c:
                c.execute("UPDATE automation_positions SET status='error', exit_attempts=10")
        self.assertEqual(self.pos()["quantity"], 3)

    def test_stale_automated_buys_are_cancelled_while_full_reads_fail(self):
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET status='closed'")
            c.execute("""INSERT INTO paper_automation_jobs (id,run_id,book,symbol,strategy,interval,candle,cutoff,status)
                         VALUES ('job',?,'live','AAPL','sma','1m','x',?,'submitted')""", (self.run_id, CLOCK.isoformat()))
            for ref, job in (("auto", "job"), ("manual", None)):
                c.execute("INSERT INTO tickets VALUES (?,'live','AAPL','BUY',1,'100','submitted',?,?)",
                          (ref, CLOCK.isoformat(), job))
                self.broker.orders[ref] = dict(client_order_id=ref, code="AAPL", symbol="AAPL", option_symbol=None,
                                               instrument_type="EQUITY", side="BUY", total_quantity="1", filled_quantity="0",
                                               filled_price=None, filled_time_at=None, place_time_at=None, status="SUBMITTED")
        self.broker.fail["orders/open-orders/list"] = [webull.WebullError("unavailable", 503)] * 50
        for _ in range(12):
            venues.poll(self.db)
            self.step(30, quotes={})
        self.assertEqual({r: o["status"] for r, o in self.broker.orders.items()}, {"auto": "CANCELLED", "manual": "SUBMITTED"})
        self.assertEqual(self.rows("SELECT id FROM tickets WHERE status='cancelled'"), [{"id": "auto"}])


class ForcedExitTests(WebullExitCase):
    def limit(self, reason, bid=1.00, age=90, row=None):
        rows = quote(bid, self.at - timedelta(seconds=age)) if bid else {}
        return pa._exit_price(self.db, row or self.rows("SELECT * FROM automation_positions")[0], rows, reason, self.at)

    def test_every_mandatory_exit_gets_a_bounded_price_from_a_stale_bid(self):
        for reason in ("session_flatten", "max_hold", "event_flatten", "signal_reversal", "time_cutoff",
                       "zero_dte_flatten"):
            self.assertEqual(self.limit(reason), Decimal("0.90"), reason)
        for reason in ("stop_loss", "take_profit", None):
            self.assertIsNone(self.limit(reason), reason)
        self.assertEqual(self.limit("max_hold", age=5), Decimal("1.00"))

    def test_no_quote_at_all_uses_the_last_price_on_record(self):
        venues.refresh(self.db, "live")
        self.assertEqual(self.limit("session_flatten", bid=None), Decimal("1.80"))
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET sizing=json_set(sizing,'$.exit_chase',json(?))",
                      ('{"reason":"session_flatten","count":9}',))
        self.assertEqual(self.limit("session_flatten", bid=None), Decimal("1.40"))   # bounded at 30%

    def test_worthless_contract_still_gets_a_price(self):
        self.assertEqual(self.limit("zero_dte_flatten", bid=0.004), Decimal("0.01"))

    def test_scalp_session_flatten_goes_out_with_dead_quotes_and_alerts(self):
        plan = dict(json.loads(self.row["exit_plan"]), premium_atr=0.2, time_cutoff=CLOCK.isoformat())
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET exit_plan=?", (json.dumps(plan),))
        venues.refresh(self.db, "live")
        self.step(1, quotes={})
        self.assertEqual(self.sells(), [("1.80", "3", "SUBMITTED")])
        self.assertEqual((self.pos()["exit_reason"], self.pos()["sizing"]["exit_alert"]["code"]),
                         ("session_flatten", "stale_exit"))

    def refused_stop(self, **plan):
        """A stop at 1.20 that the broker refused, on a position with these deadlines."""
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET exit_plan=json_patch(exit_plan,?)", (json.dumps(plan),))
        self.broker.fail["orders/place"] = [webull.WebullError("invalid", 400)]
        self.step(0, 1.20)
        self.assertEqual((self.pos()["status"], self.pos()["sizing"]["exit_chase"]["reason"]), ("open", "stop_loss"))

    def test_a_latched_stop_never_hides_the_cutoff(self):
        self.refused_stop(time_cutoff=(self.at + timedelta(seconds=20)).isoformat())
        self.step(12, quotes={})
        self.assertEqual(self.sells(), [])                             # not due yet, and no live price for a stop
        self.step(9, quotes={})
        self.assertEqual(self.sells(), [("1.80", "3", "SUBMITTED")])
        self.assertEqual((self.pos()["exit_reason"], self.pos()["sizing"]["exit_chase"]["reason"]),
                         ("time_cutoff", "time_cutoff"))

    def test_a_latched_stop_never_hides_the_zero_dte_flatten(self):
        self.refused_stop()
        self.at = risk.flatten_time("2026-12-21") + timedelta(seconds=1)
        self.step(0, quotes={})
        self.assertEqual((self.pos()["exit_reason"], len(self.sells())), ("zero_dte_flatten", 1))

    def test_a_due_deadline_does_not_replace_a_working_sell(self):
        self.step(0, 1.20)
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET exit_plan=json_patch(exit_plan,?)",
                      (json.dumps({"time_cutoff": self.at.isoformat()}),))
        self.step(5, quotes={})
        self.assertEqual(self.sells(), [("1.20", "3", "SUBMITTED")])
        self.step(11, quotes={})                                       # its time limit passed: cancelled, then replaced
        self.assertEqual([s[2] for s in self.sells()], ["CANCELLED", "SUBMITTED"])
        self.assertEqual(self.pos()["exit_reason"], "time_cutoff")

    def test_a_stop_in_error_is_retried_quickly_once_a_deadline_is_due(self):
        with transaction(self.db) as c:
            c.execute("""UPDATE automation_positions SET status='error', exit_reason='stop_loss', exit_attempts=10, exit_at=?,
                         exit_plan=json_patch(exit_plan,?)""",
                      (CLOCK.isoformat(), json.dumps({"time_cutoff": CLOCK.isoformat()})))
        [row] = self.rows("SELECT * FROM automation_positions")
        self.assertEqual(pa._recover_error(self.db, row, CLOCK + timedelta(seconds=30)), "error_retry")

    def test_mandatory_exit_in_error_retries_every_30_seconds(self):
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET status='error', exit_reason='max_hold', exit_attempts=10, exit_at=?",
                      (CLOCK.isoformat(),))
        [row] = self.rows("SELECT * FROM automation_positions")
        self.assertIsNone(pa._recover_error(self.db, row, CLOCK + timedelta(seconds=29)))
        self.assertEqual(pa._recover_error(self.db, row, CLOCK + timedelta(seconds=30)), "error_retry")

    def test_blind_price_stops_raise_an_alert_that_clears(self):
        for seconds in (0, 60, 61):
            self.step(seconds, quotes={})
        self.assertEqual(self.pos()["sizing"]["exit_alert"]["code"], "stale_quote")
        self.step(2, 2.0)
        self.assertNotIn("exit_alert", self.pos()["sizing"])


class AttemptTests(Case):
    def test_a_missing_option_quote_never_blocks_another_stop(self):
        _, option = self.position(code=CODE, instrument="option", entry=2.0, quantity=1, opened=CLOCK - timedelta(minutes=5),
                                  plan=risk.build_exit_plan(2.0, stop_pct=0.35, expiry="2026-12-21",
                                                            time_cutoff=CLOCK - timedelta(minutes=1)))
        _, stock = self.position(entry=100, quantity=1, opened=CLOCK - timedelta(minutes=5))
        self.hold_shares(1)
        with transaction(self.db) as c:
            c.execute("INSERT INTO contracts VALUES ('live',?,1,'200','0.00',?)", (CODE, CLOCK.isoformat()))
        trade(self.db, "AAPL", 50, CLOCK)
        with patch.object(option_chain, "quotes", side_effect=AssertionError("network inside the exit pass")):
            events = pa.monitor_exits(self.db, now=CLOCK, option_quotes=lambda codes: {})
        self.assertIn((stock["id"], "stop_loss", "submitted"), events)
        [row] = self.rows("SELECT * FROM automation_positions WHERE instrument='option'")
        sizing = json.loads(row["sizing"])
        self.assertEqual((row["id"], sizing["exit_chase"]["reason"]), (option["id"], "time_cutoff"))

    def test_a_missing_price_keeps_a_mandatory_exit_latched_and_visible(self):
        self.position(code=CODE, instrument="option", entry=2.0, quantity=1, opened=CLOCK - timedelta(minutes=5),
                      plan=risk.build_exit_plan(2.0, stop_pct=0.35, expiry="2026-12-21",
                                                time_cutoff=CLOCK - timedelta(minutes=1)))
        with transaction(self.db) as c:
            c.execute("INSERT INTO contracts VALUES ('live',?,1,'200','0.00',?)", (CODE, CLOCK.isoformat()))
        pa.monitor_exits(self.db, now=CLOCK, option_quotes=lambda codes: {})
        [row] = self.rows("SELECT * FROM automation_positions")
        sizing = json.loads(row["sizing"])
        self.assertEqual((row["status"], sizing["exit_chase"]["reason"], sizing["exit_alert"]["code"]),
                         ("unresolved_exit", "time_cutoff", "exit_unresolved"))
        later = CLOCK + timedelta(seconds=12)
        pa.monitor_exits(self.db, now=later, option_quotes=lambda codes: quote(1.0, later))
        self.assertEqual(self.rows("SELECT price FROM tickets WHERE side='SELL'"), [{"price": "1.00"}])

    def test_delayed_bid_leaves_forced_local_option_exit_unresolved(self):
        run, lot = self.position(code=CODE, instrument="option", entry=2.0, quantity=1, opened=CLOCK - timedelta(minutes=5),
                                 plan=risk.build_exit_plan(2.0, stop_pct=0.35, expiry="2026-12-21",
                                                           time_cutoff=CLOCK - timedelta(minutes=1)))
        delayed = quote(4.0, CLOCK - timedelta(minutes=15))
        delayed[CODE].update(delayed=True, delay=15)
        with transaction(self.db) as c:
            c.execute("INSERT INTO contracts VALUES ('live',?,1,'200','4.00',?)", (CODE, CLOCK.isoformat()))
        pa.monitor_exits(self.db, now=CLOCK, option_quotes=lambda codes: delayed)
        current = pa.automation_state(self.db, run)
        [position] = current["positions"]
        self.assertEqual((position["id"], position["status"], position["exit_price"], position["closed_at"]),
                         (lot["id"], "unresolved_exit", None, None))
        self.assertEqual(position["sizing"]["exit_request"]["valuation_estimate"], "4.0")
        self.assertEqual(position["sizing"]["exit_request"]["limit"], "3.60")
        self.assertEqual(position["sizing"]["exit_alert"]["code"], "exit_unresolved")
        self.assertFalse(current["flat"])
        self.assertFalse(self.rows("SELECT * FROM standing_exit_fills"))
        self.assertFalse(self.rows("SELECT * FROM tickets WHERE side='SELL'"))
        self.assertEqual(self.rows("SELECT qty FROM contracts"), [{"qty": 1}])
        later = (CLOCK + timedelta(minutes=1)).isoformat()
        with transaction(self.db) as c:
            c.executemany("""INSERT INTO automation_positions
                (id, run, book, symbol, code, instrument, venue, quantity, entry_price, exit_plan, created_at, closed_at, status)
                SELECT ?, run, book, symbol, code, instrument, venue, quantity, entry_price, exit_plan, ?, ?, 'closed'
                FROM automation_positions WHERE id=?""", ((f"closed-{i}", later, later, lot["id"]) for i in range(65)))
        view = pa.automation_state(self.db, run)
        assert [row["id"] for row in view["positions"]] == [lot["id"]]
        assert len(view["exits"]) == 20

    def test_a_stop_bar_seen_once_survives_a_failed_submission(self):
        _, row = self.position(entry=100, quantity=5, venue="webull", opened=CLOCK - timedelta(minutes=5))
        minute = CLOCK - timedelta(minutes=2)
        trade(self.db, "AAPL", 90, minute + timedelta(seconds=5))              # the only print through the stop
        trade(self.db, "AAPL", 101, CLOCK)
        prices = []

        def submit(db, book, code, option, side, qty, limit, ref):
            prices.append(limit)
            raise ValueError("preview failed")

        pa.monitor_exits(self.db, now=CLOCK, submit=submit)
        later = CLOCK + timedelta(seconds=12)
        trade(self.db, "AAPL", 101, later)
        pa.monitor_exits(self.db, now=later, submit=submit)
        self.assertEqual(len(prices), 2)

    def test_a_successful_partial_exit_resets_the_attempt_counter(self):
        _, row = self.position(entry=100, quantity=5)
        self.hold_shares(5)
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET exit_attempts=7")
        [row] = self.rows("SELECT * FROM automation_positions")
        stop = risk.ExitDecision("exit", "stop_loss", 98.0)
        trade(self.db, "AAPL", 97, CLOCK)
        self.assertEqual(pa._route_exit(self.db, row, stop, {}, venues.submit, CLOCK), "submitted")
        first = self.rows("SELECT request_id FROM paper_orders")
        with transaction(self.db) as c:
            c.execute("UPDATE paper_orders SET quantity=2")
        trade(self.db, "AAPL", 97, CLOCK + timedelta(seconds=1))
        process_live_account(self.db)
        [row] = self.rows("SELECT * FROM automation_positions")
        self.assertEqual(pa._settle_exit(self.db, row, CLOCK), "partial")
        [row] = self.rows("SELECT * FROM automation_positions")
        self.assertEqual((row["quantity"], row["exit_attempts"]), (3, 0))
        for _ in range(8):                                             # reuse every old attempt number
            pa._route_exit(self.db, row, stop, {}, venues.submit, CLOCK)
            with transaction(self.db) as c:
                c.execute("UPDATE automation_positions SET status='open', exit_order=NULL, exit_attempts=0")
        requests = self.rows("SELECT request_id FROM paper_orders")
        self.assertEqual(len({r["request_id"] for r in requests}), len(requests))
        self.assertGreater(len(requests), len(first))


class EntryTimeoutTests(Case):
    def due(self, interval, age, side="BUY"):
        if not self.rows("SELECT 1 FROM paper_automation_runs"):
            self.start(mode="sma")
            FakeWebull().link(self.db)
        [run_id] = self.rows("SELECT id FROM paper_automation_runs")[0].values()
        with transaction(self.db) as c:
            c.execute("""INSERT INTO paper_automation_jobs (id,run_id,book,symbol,strategy,interval,candle,cutoff,status)
                         VALUES (?,?,'live','AAPL','sma',?,?,?,'submitted')""",
                      (f"j{interval}{age}{side}", run_id, interval, f"{interval}{age}{side}", CLOCK.isoformat()))
            ref = f"t{interval}{age}{side}"
            c.execute("INSERT INTO tickets VALUES (?,'live','AAPL',?,1,'100','submitted',?,?)",
                      (ref, side, (CLOCK - timedelta(seconds=age)).isoformat(), f"j{interval}{age}{side}"))
        data = {"broker_orders": [dict(ref=ref, side=side, status="submitted", filled_qty="0")]}
        from backend.tests.test_wave2_automation import Clock
        with patch.object(venues, "sandbox") as sandbox, patch.object(venues, "datetime", Clock):
            venues.cancel_paused_entries(self.db, "live", "fixture-account", data)
        return bool(sandbox.call_count)

    def test_unfilled_entry_is_cancelled_after_one_bar_or_five_minutes(self):
        self.assertEqual([self.due("1m", 299), self.due("1m", 300)], [False, True])
        self.assertEqual([self.due("15m", 899), self.due("15m", 900)], [False, True])
        self.assertFalse(self.due("1m", 9999, side="SELL"))


@pytest.mark.thread
class EngineStopTests(Case):
    def test_stopping_the_engine_drops_unstarted_orders_and_refuses_new_ones(self):
        release, started, ran, seen = threading.Event(), threading.Semaphore(0), [], {}

        def job(number):
            started.release()
            release.wait(5)
            ran.append(number)

        def one_pass(db, *, option_quotes, dispatch):
            seen.setdefault("dispatch", dispatch)
            if "jobs" not in seen:
                seen["jobs"] = [dispatch(lambda n=n: job(n)) for n in range(6)]
            return []

        async def drive():
            engine = asyncio.create_task(pa.run_exit_engine(self.db, interval=0.01))
            for _ in range(4):
                await asyncio.to_thread(started.acquire, timeout=5)
            engine.cancel()
            await asyncio.gather(engine, return_exceptions=True)

        with patch.object(pa, "monitor_exits", one_pass):
            asyncio.run(drive())
        with self.assertRaises(RuntimeError):
            seen["dispatch"](lambda: job(9))
        release.set()
        for done in seen["jobs"][:4]:
            done.result(5)                                      # an order already under way still finishes
        self.assertEqual((sorted(ran), [j.cancelled() for j in seen["jobs"]]), ([0, 1, 2, 3], [False] * 4 + [True] * 2))

    def test_the_owner_can_wait_for_exit_work_within_a_time_limit(self):
        release, started = threading.Event(), threading.Event()

        def one_pass(db, *, option_quotes, dispatch):
            started.set()
            release.wait(5)
            return []

        async def drive():
            engine = asyncio.create_task(pa.run_exit_engine(self.db, interval=0.01))
            await asyncio.to_thread(started.wait, 5)
            engine.cancel()
            await asyncio.gather(engine, return_exceptions=True)

        with patch.object(pa, "monitor_exits", one_pass):
            asyncio.run(asyncio.wait_for(self.stop_while_busy(drive, release), 10))

    async def stop_while_busy(self, drive, release):
        await drive()
        self.assertFalse(await asyncio.to_thread(pa.finish_exit_work, 0.05))      # the pass is still running
        release.set()
        self.assertTrue(await asyncio.to_thread(pa.finish_exit_work, 5))
