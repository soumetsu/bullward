"""Trading hours of manual paper stock orders: local fills, the Webull payload, refusals and the database step. No network."""
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import sqlite3
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from backend import database, liquidation, main, option_routes, order_hours, paper, venues, webull
from backend.observations import record_observation
from backend.tests.fake_webull import FakeWebull

# Tuesday, December 15, 2026 in New York (UTC-5). Night belongs to Wednesday's session.
MORNING, NOON, EVENING, NIGHT = (datetime(2026, 12, 15, *at, tzinfo=UTC) for at in ((12, 0), (17, 0), (22, 0), (23, 59)))
NIGHT += timedelta(hours=3)         # 9:59 PM
SATURDAY = datetime(2026, 12, 19, 17, 0, tzinfo=UTC)
OPTION = "SPY261221C00500000"


@pytest.mark.parametrize("hours, open_at", [("regular", (NOON,)), ("extended", (MORNING, NOON, EVENING)),
                                            ("all_day", (MORNING, NOON, EVENING, NIGHT))])
def test_which_trades_lie_inside_the_hours(hours, open_at):
    moments = (MORNING, NOON, EVENING, NIGHT, SATURDAY)
    assert tuple(at for at in moments if order_hours.trades(hours, at)) == open_at


def test_the_edges_of_the_sessions():
    at = lambda hour, minute: datetime(2026, 12, 15, hour, minute, tzinfo=UTC)      # noqa: E731
    assert [order_hours.trades("regular", moment) for moment in (at(14, 29), at(14, 30), at(20, 59), at(21, 0))] == [False, True, True, False]
    assert [order_hours.trades("extended", moment) for moment in (at(8, 59), at(9, 0), at(21, 0))] == [False, True, True]
    evening = datetime(2026, 12, 16, 0, 59, tzinfo=UTC)
    assert order_hours.trades("extended", evening) and not order_hours.trades("extended", evening + timedelta(minutes=1))
    holiday_eve = datetime(2026, 12, 25, 2, 0, tzinfo=UTC)      # 9 PM before Christmas: no session follows
    assert not order_hours.trades("all_day", holiday_eve)


# ---------------------------------------------------------------------------------------------------- local paper

class Desk:
    def __init__(self, db, monkeypatch):
        self.db, self.at, self.sent = db, NOON, 0
        desk = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return desk.at
        monkeypatch.setattr(paper, "datetime", Clock)
        with paper.transaction(db) as c:
            c.execute("UPDATE paper_accounts SET symbol='AAPL', cash='100000' WHERE id='live'")

    def order(self, action="buy", quantity=1, order_type="limit", price="100", **own):
        self.sent += 1
        return paper.execute_action(self.db, "live", "AAPL", action, own.pop("key", f"order-{self.sent}"), quantity,
                                    order_type=order_type, trigger_price=price, **own)

    def trade(self, price, traded, received=None, kind="stock_trade"):
        self.at = received or traded + timedelta(milliseconds=40)
        self.sent += 1
        record_observation(self.db, {"id": "AAPL", "time": int(traded.timestamp() * 1000), "price": price, "kind": kind},
                           self.at, source_event_id=str(self.sent))
        paper.process_live_account(self.db)
        return self.status()

    def status(self):
        with paper.transaction(self.db) as c:
            return [row[0] for row in c.execute("SELECT status FROM paper_orders ORDER BY id")]


@pytest.fixture
def desk(temp_db, monkeypatch):
    return Desk(temp_db, monkeypatch)


@pytest.mark.parametrize("hours, evening, night, morning", [
    ("regular", "pending", "pending", "pending"), ("extended", "filled", "filled", "filled"), ("all_day", "filled", "filled", "filled"),
    (None, "filled", "filled", "filled")])
def test_a_limit_order_fills_only_inside_its_hours(desk, hours, evening, night, morning):
    desk.at = EVENING
    assert desk.order(hours=hours)["hours"] == hours
    assert desk.trade(99, EVENING + timedelta(minutes=1)) == [evening]
    assert desk.trade(99, NIGHT) == [night]
    assert desk.trade(99, MORNING + timedelta(days=1)) == [morning]
    assert desk.trade(99, NOON + timedelta(days=1)) == ["filled"]


def test_the_night_belongs_to_24_hours_only(desk):
    desk.at = NIGHT - timedelta(minutes=5)
    desk.order(hours="extended")
    desk.order(hours="all_day")
    assert desk.trade(99, NIGHT) == ["pending", "filled"]
    assert desk.trade(101, MORNING + timedelta(days=1)) == ["pending", "filled"]        # above the limit
    assert desk.trade(100, MORNING + timedelta(days=1, minutes=1)) == ["filled", "filled"]


def test_a_trade_from_before_the_order_never_fills_it(desk):
    """At night the feed repeats the last evening trade, and that price is no longer on offer."""
    desk.at = NIGHT
    desk.order(hours="all_day")
    for kind in ("stock_trade", "stock_snapshot"):
        assert desk.trade(99, EVENING, received=NIGHT + timedelta(minutes=1), kind=kind) == ["pending"]
    assert desk.trade(99, NIGHT + timedelta(minutes=2)) == ["filled"]


def test_an_order_without_hours_keeps_its_older_rule(desk):
    desk.order()
    assert desk.trade(99, MORNING, received=NOON + timedelta(minutes=1), kind="stock_snapshot") == ["pending"]
    assert desk.trade(99, EVENING) == ["filled"]


def test_the_time_of_the_trade_counts_and_not_when_it_arrives(desk):
    desk.order(hours="regular")
    desk.order(hours="extended", price="98")
    last = datetime(2026, 12, 15, 20, 59, 59, tzinfo=UTC)
    assert desk.trade(99, last, received=last + timedelta(seconds=3)) == ["filled", "pending"]
    evening = datetime(2026, 12, 16, 1, 0, tzinfo=UTC)          # 8 PM: extended hours are over
    assert desk.trade(98, evening, received=MORNING + timedelta(days=1)) == ["filled", "pending"]


def test_a_sale_at_a_limit_waits_for_its_hours_too(desk):
    desk.order("buy", 2, "market", None)
    desk.trade(100, NOON + timedelta(minutes=1))
    desk.at = EVENING
    desk.order("sell", 1, price="101", hours="regular")
    desk.order("close", None, price="101", hours="extended")
    assert desk.trade(102, EVENING + timedelta(minutes=1)) == ["filled", "pending", "filled"]


def test_a_stop_with_hours_triggers_in_regular_hours_only(desk):
    desk.at = EVENING
    desk.order(order_type="stop", price="105", hours="regular")
    assert desk.trade(106, EVENING + timedelta(minutes=1)) == ["pending"]
    assert desk.trade(106, NOON + timedelta(days=1)) == ["filled"]


@pytest.mark.parametrize("own", [dict(order_type="market", price=None), dict(order_type="stop", price="98")])
def test_a_market_order_and_a_triggered_stop_wait_for_the_regular_open(desk, own):
    desk.at = EVENING
    desk.order(**own)
    assert desk.trade(99, EVENING + timedelta(minutes=1)) == ["pending"]
    assert desk.trade(99, NIGHT) == ["pending"]
    assert desk.trade(99, MORNING + timedelta(days=1)) == ["pending"]
    opened = datetime(2026, 12, 16, 14, 30, tzinfo=UTC)
    assert desk.trade(99, opened - timedelta(milliseconds=1)) == ["pending"]
    assert desk.trade(101, opened) == ["filled"]
    with paper.transaction(desk.db) as c:
        assert Decimal(c.execute("SELECT price FROM paper_fills").fetchone()[0]) > 101, "the price of the open, with the spread"


def test_no_market_order_fills_on_a_weekend_or_a_holiday(desk):
    desk.at = datetime(2026, 12, 24, 19, 0, tzinfo=UTC)         # Christmas Eve closes at 1 PM
    desk.order(order_type="market", price=None)
    for day in (24, 25, 26):
        assert desk.trade(99, datetime(2026, 12, day, 19, 30, tzinfo=UTC)) == ["pending"]
    assert desk.trade(99, datetime(2026, 12, 28, 15, 0, tzinfo=UTC)) == ["filled"]


def test_a_print_that_arrives_late_fills_only_an_order_sent_before_the_close(desk):
    close = datetime(2026, 12, 15, 21, 0, tzinfo=UTC)
    desk.at = close - timedelta(seconds=1)
    desk.order(order_type="market", price=None)
    desk.at = close + timedelta(seconds=1)
    desk.order(order_type="market", price=None)
    assert desk.trade(99, close - timedelta(seconds=2), received=close + timedelta(seconds=3)) == ["filled", "pending"]


def pinned(desk, **own):
    with paper.transaction(desk.db) as c:
        quote = paper._last_trade(c, "AAPL")
    return desk.order(order_type="market", price=None, quote_id=quote["id"], **own)


@pytest.mark.parametrize("traded, now", [
    (EVENING, EVENING + timedelta(minutes=1)), (NOON, EVENING), (MORNING, NOON),
    (NOON - timedelta(days=1), NOON), (SATURDAY - timedelta(days=1), SATURDAY)])
def test_the_displayed_trade_is_no_fill_outside_its_own_session(desk, traded, now):
    desk.trade(99, traded)
    desk.at = now
    assert paper.paper_state(desk.db, "live", "AAPL")["last_trade"]["in_session"] is False
    with pytest.raises(ValueError, match="regular hours only"):
        pinned(desk)
    assert desk.status() == [], "a refused order leaves nothing behind"


def test_the_displayed_trade_of_this_session_still_fills_at_once(desk):
    desk.trade(99, NOON)
    desk.at = NOON + timedelta(minutes=5)
    assert paper.paper_state(desk.db, "live", "AAPL")["last_trade"]["in_session"] is True
    filled = pinned(desk, key="again")
    assert filled["status"] == "filled"
    desk.at = EVENING
    assert pinned(desk, key="again")["id"] == filled["id"], "a repeat after the close gets its answer, not a refusal"


def test_closing_what_the_ai_bought_says_when_it_sells(desk, monkeypatch):
    monkeypatch.setattr(liquidation, "datetime", paper.datetime)
    monkeypatch.setattr(liquidation, "plan", lambda c, book: [dict(code="AAPL", qty=1, option=False)])
    desk.order("buy", 2, "market", None)
    desk.trade(99, NOON + timedelta(minutes=1))
    desk.at = EVENING
    assert liquidation.close(desk.db, "live", liquidation.preview(desk.db, "live")) == ["AAPL pending (sells at the next regular open)"]


@pytest.mark.parametrize("side, decided, waits", [
    ("sell", datetime(2026, 12, 15, 21, 0, tzinfo=UTC), True), ("sell", EVENING, True), ("sell", NOON, False),
    ("sell", datetime(2026, 12, 15, 20, 59, 30, tzinfo=UTC), True), ("sell", datetime(2026, 12, 15, 20, 54, 59, tzinfo=UTC), False),
    ("buy", datetime(2026, 12, 15, 20, 59, 30, tzinfo=UTC), False), ("buy", datetime(2026, 12, 15, 21, 0, tzinfo=UTC), False)])
def test_only_a_sale_still_good_at_the_close_is_still_good_at_the_next_open(side, decided, waits):
    opened = datetime(2026, 12, 16, 14, 30, tzinfo=UTC)
    account = {"cursor_id": None}
    assert paper._fillable_from({"side": side}, account, decided, opened) == (opened if waits else decided)
    assert paper._fillable_from({"side": side}, {"cursor_id": 5}, decided, opened) == decided, "Replay keeps its rules"


@pytest.mark.parametrize("decided, status", [
    (datetime(2026, 12, 15, 20, 59, 30, tzinfo=UTC), "filled"), (datetime(2026, 12, 15, 20, 50, tzinfo=UTC), "rejected")])
def test_an_automated_sale_that_found_no_trade_before_the_close_fills_at_the_open(desk, monkeypatch, decided, status):
    """Review of Prompt 89: it was rejected as too old at the open, and the position stayed without its exit."""
    desk.order("buy", 1, "market", None)
    desk.trade(99, NOON + timedelta(minutes=1))
    job = dict(id=1, run_id=1, status="pending", cutoff=decided.isoformat(), enabled=1, paused_at=None)
    monkeypatch.setattr(paper, "_linked_job", lambda connection, order_id: job)
    desk.at = decided + timedelta(seconds=15)
    desk.order("sell", 1, "market", None)
    desk.trade(98, datetime(2026, 12, 15, 21, 5, tzinfo=UTC))
    assert desk.status()[-1] == "pending", "after hours is no time for a market order"
    desk.trade(97, datetime(2026, 12, 16, 14, 30, 5, tzinfo=UTC))
    assert desk.status()[-1] == status


def test_the_time_of_a_sale_never_moves_within_its_session():
    decided, traded = datetime(2026, 12, 15, 20, 58, tzinfo=UTC), datetime(2026, 12, 15, 20, 59, tzinfo=UTC)
    assert paper._fillable_from({"side": "sell"}, {"cursor_id": None}, decided, traded) == decided


@pytest.mark.parametrize("own, why", [
    (dict(order_type="stop", hours="extended"), "Stop orders work in regular hours only"),
    (dict(order_type="stop", hours="all_day"), "Stop orders work in regular hours only"),
    (dict(order_type="market", price=None, hours="extended"), "limit and stop orders"),
    (dict(order_type="market", price=None, hours="regular"), "limit and stop orders"),
    (dict(hours="extended", cursor=1), "live paper account"), (dict(hours="night"), "Unknown trading hours")])
def test_hours_that_an_order_cannot_have_are_refused(desk, own, why):
    with pytest.raises(ValueError, match=why):
        desk.order(**own)
    assert desk.status() == []


def test_a_repeated_request_with_other_hours_is_another_order(desk):
    first = desk.order(hours="extended", key="same")
    assert desk.order(hours="extended", key="same")["id"] == first["id"]
    for hours in ("regular", "all_day", None):
        with pytest.raises(ValueError, match="different order"):
            desk.order(hours=hours, key="same")


def test_the_page_sends_and_reads_the_hours(desk, monkeypatch):
    monkeypatch.setattr(main.app.state, "feed", SimpleNamespace(db_path=desk.db), raising=False)
    http = TestClient(main.app, base_url="http://127.0.0.1:8001")
    body = dict(symbol="AAPL", action="buy", quantity=1, order_type="limit", trigger_price="100", request_id=str(uuid4()))
    sent = http.post("/api/paper/orders", json=dict(body, hours="extended"))
    assert (sent.status_code, sent.json()["hours"]) == (200, "extended")
    assert [row["hours"] for row in http.get("/api/paper", params=dict(symbol="AAPL")).json()["orders"]] == ["extended"]
    refused = http.post("/api/paper/orders", json=dict(body, request_id=str(uuid4()), order_type="stop", hours="all_day"))
    assert refused.status_code == 409 and "regular hours only" in refused.json()["detail"]
    assert http.post("/api/paper/orders", json=dict(body, request_id=str(uuid4()), hours="night")).status_code == 422


# ---------------------------------------------------------------------------------------------------- Webull paper

@pytest.fixture
def broker(temp_db, monkeypatch):
    broker = FakeWebull()
    broker.link(temp_db)
    monkeypatch.setattr(venues, "sandbox", broker)
    return broker


def buy(db, ref="one", code="AAPL", option=False, side="BUY", **own):
    return venues.submit(db, "live", code, option, side, 1, Decimal("100"), ref, **own)


def orders(broker, path="orders/place"):
    return [order for _, _, body in broker.paths(path) for order in body["new_orders"]]


@pytest.mark.parametrize("hours, webulls, text", [("regular", "CORE", "limit 100. Check"), ("extended", "ALL", "limit 100 · extended hours. Check"),
                                                  ("all_day", "ALL_DAY", "limit 100 · 24 hours. Check")])
def test_webull_gets_the_session_of_the_hours(temp_db, broker, hours, webulls, text):
    status, message = buy(temp_db, hours=hours)
    assert status == "submitted" and text in message
    for path in ("orders/preview", "orders/place"):
        order, = orders(broker, path)
        assert (order["support_trading_session"], order["order_type"], order["time_in_force"]) == (webulls, "LIMIT", "DAY")


def test_an_order_without_hours_stays_in_regular_hours(temp_db, broker):
    buy(temp_db)
    assert [order["support_trading_session"] for order in orders(broker)] == ["CORE"]
    assert "support_trading_session" not in venues.payload(OPTION, True, "BUY", 1, "1", "ref")


@pytest.mark.parametrize("own, why", [
    (dict(code=OPTION, option=True), "Options trade in regular hours only"), (dict(job="7"), "stock order of your own"),
    (dict(protective=True, side="SELL"), "stock order of your own"),
    (dict(bracket={"kind": "OTOCO", "take_profit": "120", "stop_loss": "90"}), "stock order of your own")])
@pytest.mark.parametrize("hours", ["extended", "all_day"])
def test_only_a_manual_stock_order_leaves_regular_hours(temp_db, broker, own, why, hours):
    with pytest.raises(ValueError, match=why):
        buy(temp_db, hours=hours, **own)
    assert not broker.calls


def refused(words, status=417):
    return webull.WebullError("invalid", status, answer=json.dumps(words).encode() if not isinstance(words, bytes) else words)


NO_NIGHT = {"error_code": "OPENAPI_NO_NIGHT_TRADING_TIME", "message": "The current period does not support placing night orders"}


def test_webulls_reason_is_shown_when_the_preview_refuses(temp_db, broker):
    broker.fail["orders/preview"] = [refused({**NO_NIGHT, "message": NO_NIGHT["message"] + " fixture-account\n" + "x" * 400})]
    with pytest.raises(ValueError) as raised:
        buy(temp_db, hours="all_day")
    text = str(raised.value)
    assert text.startswith('Webull did not take this order. It says: "The current period does not support placing night orders')
    assert "fixture-account" not in text and "\n" not in text and len(text) < 270
    assert not orders(broker)
    with paper.transaction(temp_db) as c:
        assert not c.execute("SELECT 1 FROM tickets").fetchone()


def test_webulls_reason_is_shown_when_the_order_itself_is_refused(temp_db, broker):
    broker.fail["orders/place"] = [refused(NO_NIGHT)]
    status, message = buy(temp_db, hours="all_day")
    assert status == "rejected" and "does not support placing night orders" in message and "Check sandbox history" not in message


@pytest.mark.parametrize("error", [refused(b"<html>"), refused(b"[" * 4096), refused([1]), refused({"message": 5}), refused({"message": " "}),
                                   refused(NO_NIGHT, 503), refused(NO_NIGHT, 429), webull.WebullError("unavailable", sent=False)])
def test_without_a_clear_reason_the_old_answer_stays(temp_db, broker, error):
    broker.fail["orders/preview"] = [error]
    with pytest.raises(webull.WebullError):
        buy(temp_db)


def test_an_automated_order_keeps_its_error(temp_db, broker):
    """Automation decides by the error itself, so it never gets the sentence for people."""
    broker.shares["AAPL"] = (1, 100)
    broker.fail["orders/preview"] = [refused(NO_NIGHT)]
    with pytest.raises(webull.WebullError):
        buy(temp_db, side="SELL", protective=True)
    broker.fail["orders/place"] = [refused(NO_NIGHT)]
    status, message = buy(temp_db, side="SELL", protective=True)
    assert status == "rejected" and "night" not in message, "the message becomes a reason in automation's own records"


def test_an_unreadable_refusal_still_settles_the_order(temp_db, broker):
    broker.fail["orders/place"] = [refused(b"[" * 200_000)]
    assert buy(temp_db)[0] == "rejected"
    with paper.transaction(temp_db) as c:
        assert [row[0] for row in c.execute("SELECT status FROM tickets")] == ["rejected"]


def test_the_ticket_route_passes_the_hours_on(temp_db, broker, monkeypatch):
    monkeypatch.setattr(main.app.state, "feed", SimpleNamespace(db_path=temp_db), raising=False)
    http = TestClient(main.app, base_url="http://127.0.0.1:8001")
    body = dict(book="live", code="AAPL", option=False, side="BUY", quantity=1, limit="100", request_id=str(uuid4()))
    assert http.post("/api/paper/tickets", json=dict(body, hours="night")).status_code == 422
    assert http.post("/api/paper/tickets", json=dict(body, hours="all_day")).json()["status"] == "submitted"
    assert [order["support_trading_session"] for order in orders(broker)] == ["ALL_DAY"]
    broker.fail["orders/preview"] = [refused(NO_NIGHT)]
    answer = http.post("/api/paper/tickets", json=dict(body, code="MSFT", hours="all_day", request_id=str(uuid4())))
    assert answer.status_code == 400 and "night orders" in answer.json()["detail"]
    assert option_routes.Ticket(**body).hours == "regular"


def test_the_order_list_names_hours_beyond_the_regular_ones():
    def row(session):
        order = dict(client_order_id="a", symbol="AAPL", side="BUY", total_quantity="1", status="SUBMITTED", support_trading_session=session)
        return venues._orders({"client_order_id": "a", "orders": [order]}, "now")[0].get("hours")
    assert [row(name) for name in ("CORE", None, "ALL", "ALL_DAY", "NIGHT")] == [None, None, "extended", "all_day", "overnight"]


@pytest.mark.parametrize("paper_account", [True, False])
def test_only_a_paper_answer_is_kept_and_never_in_the_text_of_the_error(monkeypatch, paper_account):
    def respond(request):
        return webull.httpx.Response(417, json=NO_NIGHT)

    async def client(self):
        return webull.httpx.AsyncClient(transport=webull.httpx.MockTransport(respond))
    path = "/trading/orders/preview" if paper_account else webull.BARS
    monkeypatch.setattr(webull, "setting", lambda name: "fixture" if "TOKEN" not in name else None)
    monkeypatch.setattr(type(webull._lane(path)), "client", client)
    with pytest.raises(webull.WebullError) as raised:
        webull._market_request(path, {}, b"{}", paper=paper_account)
    assert bool(raised.value.answer) is paper_account and "night" not in str(raised.value) + repr(raised.value)


# ---------------------------------------------------------------------------------------------------- database v18

def test_older_orders_come_through_without_hours(tmp_path):
    path = tmp_path / "v17.sqlite3"
    with mock.patch.object(database, "SCHEMA_VERSION", 17):
        database.migrate_database(path)
    with closing(sqlite3.connect(path)) as c, c:
        c.execute("""INSERT INTO paper_orders (account_id, request_id, symbol, action, side, quantity, submitted_at, after_id, status,
                     order_type, trigger_price) VALUES ('live','old','SPY','buy','buy',1,'2026-12-15T17:00:00.000000Z',0,'pending','limit','100')""")
    database.migrate_database(path)
    with closing(sqlite3.connect(path)) as c:
        assert c.execute("SELECT request_id, status, hours FROM paper_orders").fetchall() == [("old", "pending", None)]
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE paper_orders SET hours='night'")
