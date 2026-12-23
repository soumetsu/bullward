"""Webull account reads and ticket submission: paging and documented fields (R0), refresh order (H12) and one order
per request ID (H10). No network."""

from decimal import Decimal
import json
from unittest.mock import patch

import pytest

from backend import option_chain, venues, webull
from backend.paper import transaction
from backend.tests.fake_webull import KEY, FakeWebull
from backend.tests.test_wave2_automation import CLOCK, Case

CODE = "SPY261221C00500000"


def group(ref, status="SUBMITTED"):
    return {"client_order_id": ref, "orders": [dict(
        client_order_id=ref, symbol="AAPL", instrument_type="EQUITY", side="BUY", total_quantity="1",
        filled_quantity="0", filled_price=None, status=status)]}


class Paged:
    """Serves each order list from fixed pages; everything else comes from the fake account."""

    def __init__(self, **lists):
        self.account, self.lists, self.asked = FakeWebull(), lists, []

    def __call__(self, path, params, body=None):
        name = {"orders/open-orders/list": "opened", "orders/historical-orders/list": "history"}.get(path)
        self.asked.append((name or path, dict(params)))
        if name not in self.lists:
            return self.account(path, params, body)
        page = self.lists[name](int(params.get("pagination_key", 0)))
        if isinstance(page, Exception):
            raise page
        return page

    def pages(self, name):
        return [params for asked, params in self.asked if asked == name]


def read(**lists):
    broker = Paged(**lists)
    with patch.object(venues, "sandbox", broker):
        return broker, venues.download(KEY)


def test_one_rule_classifies_every_order_report():
    cases = [  # status, filled quantity, execution price, units seen before -> kind, units
        ("submitted", None, None, 0, "working", None), ("partially_filled", "1", "2", 0, "working", 1),
        ("filled", "3", "2", 0, "known", 3), ("filled", None, "2", 0, "known", 3), ("filled", "", None, 0, "known", 3),
        ("cancelled", "0", None, 0, "known", 0), ("cancelled", "1", "2", 1, "known", 1), ("failed", "0", None, 0, "known", 0),
        ("failed", None, None, 0, "refused", 0), ("rejected", None, "0", 0, "refused", 0),
        ("failed", None, "2", 0, "uncertain", None), ("rejected", None, None, 1, "uncertain", None),
        ("cancelled", None, None, 0, "uncertain", None), ("canceled", None, "2", 0, "uncertain", None),
        ("expired", "", None, 0, "uncertain", None), ("cancelled", "nan", None, 0, "uncertain", None),
        ("cancelled", "-1", None, 0, "uncertain", None), ("cancelled", "0.5", "2", 0, "uncertain", None),
        ("filled", "2", "2", 0, "uncertain", 2), ("cancelled", "1", "2", 2, "uncertain", 1)]
    for status, filled, price, seen, kind, units in cases:
        for sized in (dict(qty="3"), dict(qty=None)):
            outcome = venues.order_outcome(dict(sized, status=status, filled_qty=filled, price=price), 3, seen)
            assert (outcome.kind, outcome.filled) == (kind, units), (status, filled, price, seen)
            assert outcome.settled == (kind in ("known", "refused"))


def test_every_page_of_open_orders_is_read_and_page_size_is_not_sent():
    pages = [{"data": [group("a")], "pagination_key": "1"}, {"data": [group("b")], "pagination_key": "2"}, {"data": [group("c")]}]
    broker, data = read(opened=pages.__getitem__)
    assert [order["ref"] for order in data["broker_orders"]] == ["a", "b", "c"]
    assert data["open_orders"] == 3
    assert [params.get("pagination_key") for params in broker.pages("opened")] == [None, "1", "2"]
    assert not any("page_size" in params for _, params in broker.asked)


def test_an_incomplete_open_list_stops_trading_but_history_is_capped():
    endless = lambda page: {"data": [group(f"r{page}", "FILLED")], "pagination_key": str(page + 1)}  # noqa: E731
    with pytest.raises(ValueError, match="Incomplete"):
        read(opened=endless)
    broken = lambda page: webull.WebullError("unavailable") if page else endless(0)  # noqa: E731
    with pytest.raises(webull.WebullError):
        read(opened=broken)
    broker, data = read(history=endless)
    assert len(broker.pages("history")) == venues.HISTORY_PAGES == len(data["broker_orders"])
    _, data = read(history=broken)
    assert [order["ref"] for order in data["broker_orders"]] == ["r0"]


@pytest.mark.parametrize("reply", [
    {}, {"data": {}}, {"data": None}, {"data": [{"client_order_id": "x"}]}, {"data": [{"orders": []}]}, "text",
    {"data": [{"client_order_id": "x", "orders": [{"status": "SUBMITTED"}]}]}])
def test_a_malformed_open_list_never_reads_as_empty(reply):
    with pytest.raises(ValueError, match="Malformed"):
        read(opened=lambda page: reply)
    with pytest.raises(ValueError, match="Malformed"):
        read(opened=lambda page: reply if page else {"data": [group("a")], "pagination_key": "1"})


def test_a_bare_list_is_only_a_whole_answer():
    assert read(opened=lambda page: [group("a")])[1]["open_orders"] == 1
    with pytest.raises(ValueError, match="Malformed"):
        read(opened=lambda page: [] if page else {"data": [group("a")], "pagination_key": "1"})


def test_positions_read_documented_fields_and_fall_back_to_the_old_ones():
    base = dict(symbol="AAPL", quantity="4", instrument_type="EQUITY", last_price="12", unrealized_profit_loss="8")
    new = venues._position(dict(base, cost_price="10", cost="999", market_value="999"))
    assert (Decimal(new["basis"]), Decimal(new["value"])) == (40, 48)
    old = venues._position(dict(base, cost="40", market_value="48", last_price=None))
    assert (old["basis"], old["value"]) == ("40", "48")
    option = venues._position(dict(base, instrument_type="OPTION", cost_price="1.5", last_price="2",
                                   legs=[{"option_contract_multiplier": "100"}]))
    assert (Decimal(option["basis"]), Decimal(option["value"])) == (600, 800)


class VenueCase(Case):
    def setUp(self):
        super().setUp()
        self.broker = FakeWebull()
        self.sandbox = patch.object(venues, "sandbox", self.broker)
        self.sandbox.start()
        self.addCleanup(self.sandbox.stop)

    def ticket(self, ref):
        [row] = self.rows(f"SELECT * FROM tickets WHERE id='{ref}'")
        return row

    def test_an_older_refresh_never_overwrites_a_newer_one(self):
        self.broker.link(self.db)
        real, nested = venues.download, []

        def slow(key, pending=()):
            data = real(key, pending)
            if not nested:                       # a second refresh starts and finishes while this one is in flight
                nested.append(True)
                self.broker.cash = "9000"
                venues.refresh(self.db, "live")
            return data

        with patch.object(venues, "download", slow):
            _, data = venues.refresh(self.db, "live")
        self.assertEqual(data["cash"], "9000")
        self.assertEqual(json.loads(self.rows("SELECT snapshot FROM sandbox_book")[0]["snapshot"])["cash"], "9000")
        self.assertEqual(self.rows("SELECT cash FROM paper_accounts WHERE id='live'")[0]["cash"], "9000")
        self.broker.cash = "8000"
        self.assertEqual(venues.refresh(self.db, "live")[1]["cash"], "8000")     # later refreshes still save

    def test_unresolved_details_are_read_in_turns(self):
        self.broker.link(self.db)
        with transaction(self.db) as c:
            for n in range(12):
                c.execute("INSERT INTO tickets VALUES (?,'live',?,'SELL',1,'10','uncertain',?,NULL)",
                          (f"t{n}", f"A{n}", venues.now()))
        for reads in (5, 5, 5, 5, 5, 5):
            self.broker.calls.clear()
            venues.refresh(self.db, "live")
            asked = [call[1]["client_order_id"] for call in self.broker.paths("orders/get")]
            self.assertEqual(len(asked), reads)
            self.seen = getattr(self, "seen", set()) | set(asked)
        self.assertEqual(len(self.seen), 12)

    def test_an_uncertain_ending_never_finishes_a_ticket(self):
        for ref, stored, final in (("a", "submitted", "uncertain"), ("b", "unconfirmed", "uncertain"), ("c", "rejected", "uncertain"),
                                   ("d", "cancelled", "cancelled"), ("e", "expired", "expired"), ("f", "filled", "filled")):
            with transaction(self.db) as c:
                c.execute("INSERT INTO tickets VALUES (?,'live','AAPL','BUY',1,'10',?,?,NULL)", (ref, stored, CLOCK.isoformat()))
                order = dict(ref=ref, code="AAPL", side="BUY", qty="1", price="10", filled_qty=None, status="cancelled")
                venues._apply_order(c, "live", order)
                self.assertEqual(c.execute("SELECT status FROM tickets WHERE id=?", (ref,)).fetchone()[0], final, ref)
                if final == "uncertain":
                    venues._apply_order(c, "live", dict(order, status="submitted"))             # an older read
                    self.assertEqual(c.execute("SELECT status FROM tickets WHERE id=?", (ref,)).fetchone()[0], final, ref)
                    venues._apply_order(c, "live", dict(order, filled_qty="0"))
                    self.assertEqual(c.execute("SELECT status FROM tickets WHERE id=?", (ref,)).fetchone()[0], "cancelled", ref)

    def test_a_finished_ticket_never_reopens(self):
        for ref, stored, reported, final in (("a", "filled", "submitted", "filled"), ("b", "cancelled", "submitted", "cancelled"),
                                             ("c", "cancelled", "filled", "filled"), ("d", "rejected", "submitted", "submitted")):
            with transaction(self.db) as c:
                c.execute("INSERT INTO tickets VALUES (?,'live','AAPL','BUY',1,'10',?,?,NULL)", (ref, stored, CLOCK.isoformat()))
                venues._apply_order(c, "live", dict(ref=ref, code="AAPL", side="BUY", qty="1", price="10",
                                                    filled_qty="1" if reported == "filled" else "0", status=reported))
            self.assertEqual(self.ticket(ref)["status"], final, ref)

    def buy(self, ref="one", qty=1, limit="10", **changes):
        return venues.submit(self.db, "live", "AAPL", False, "BUY", qty, Decimal(limit), ref, **changes)

    def test_a_retried_webull_request_places_one_order(self):
        self.broker.link(self.db)
        self.broker.fail["orders/place"] = [webull.WebullError("unavailable")]
        self.assertEqual(self.buy()[0], "unconfirmed")
        status, message = self.buy()
        self.assertEqual(status, "unconfirmed")
        self.assertIn("not sent again", message)
        self.assertEqual(len(self.broker.paths("orders/place")), 1)
        with self.assertRaisesRegex(ValueError, "different order"):
            self.buy(qty=2)
        with self.assertRaisesRegex(ValueError, "different order"):
            self.buy(limit="11")
        with self.assertRaisesRegex(ValueError, "Already submitted"):
            self.buy(protective=True)
        with self.assertRaisesRegex(ValueError, "different order"):
            self.buy(bracket={"take_profit": "12", "stop_loss": "9"})
        with self.assertRaisesRegex(ValueError, "different order"):
            venues.submit(self.db, "live", "AAPL", True, "BUY", 1, Decimal("10"), "one")
        self.assertEqual(len(self.broker.paths("orders/place")), 1)

    def test_one_request_id_never_fills_two_different_orders_at_once(self):
        other = "QQQ261221C00500000"
        quote = {"bid": 1.0, "ask": 1.0, "time": int(CLOCK.timestamp() * 1000)}
        nested = []

        def executable(*args):
            if not nested:                      # the second order starts and finishes during the first one's quote check
                nested.append(True)
                venues.submit(self.db, "live", other, True, "BUY", 1, Decimal("1.50"), "one")
            return Decimal("1.00")

        with patch.object(option_chain, "listed", return_value=[{"symbol": CODE}, {"symbol": other}]), \
                patch.object(option_chain, "quotes", return_value={CODE: quote, other: quote}), \
                patch.object(option_chain, "executable", side_effect=executable):
            with self.assertRaisesRegex(ValueError, "different order"):
                venues.submit(self.db, "live", CODE, True, "BUY", 1, Decimal("1.05"), "one")
        self.assertEqual(self.rows("SELECT code FROM contracts"), [{"code": other}])

    def test_a_retried_local_option_request_fills_once(self):
        def order(quantity, limit="1.05"):
            quote = {"bid": 1.0, "ask": 1.0, "time": int(CLOCK.timestamp() * 1000)}
            with patch.object(option_chain, "listed", return_value=[{"symbol": CODE}]), \
                    patch.object(option_chain, "quotes", return_value={CODE: quote}), \
                    patch.object(option_chain, "executable", return_value=Decimal("1.00")):
                return venues.submit(self.db, "live", CODE, True, "BUY", quantity, Decimal(limit), "one")

        self.assertEqual([order(2)[0], order(2)[0]], ["filled", "filled"])
        self.assertEqual([row["qty"] for row in self.rows("SELECT qty FROM contracts")], [2])
        with self.assertRaisesRegex(ValueError, "different order"):
            order(1)
        with self.assertRaisesRegex(ValueError, "different order"):
            order(2, "1.50")
        self.assertEqual(order(2, "1.0500")[0], "filled")       # the same price written differently
        self.assertEqual([row["qty"] for row in self.rows("SELECT qty FROM contracts")], [2])
