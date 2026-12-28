"""Prompt 94: change and cancel open paper orders, in the local simulator and in the linked Webull paper account. Every
Webull call goes to an in-memory account or a mocked transport. No network."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
from threading import Barrier, BrokenBarrierError, Event
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from backend import auth, paper, paper_order_routes, venues, webull
from backend.brokers import redaction
from backend.tests.fake_webull import KEY, FakeWebull, refusal
from backend.tests.test_order_hours import EVENING, MORNING, NIGHT, NOON, Desk

OPTION = "SPY261221C00500000"
ACTIVE = datetime(2026, 12, 15, 17, tzinfo=UTC).isoformat()


# ------------------------------------------------------------------------------------------------------- helpers

def client(db, token=None):
    """The routes alone: main.py mounts the same router."""
    app = FastAPI()
    app.state.feed = SimpleNamespace(db_path=db)
    app.include_router(paper_order_routes.router)
    return TestClient(app, base_url="http://127.0.0.1:8001", cookies={auth.COOKIE_NAME: token} if token else None)


def query(db, sql, *args):
    with paper.transaction(db) as c:
        return [dict(row) for row in c.execute(sql, args)]


def run(db):
    if not query(db, "SELECT 1 FROM paper_automation_runs WHERE id='run'"):
        query(db, """INSERT INTO paper_automation_runs (id,book,symbol,interval,strategy,short_window,long_window,started_at,
                     enabled,test_mode) VALUES ('run','live','AAPL','5m','x',2,3,?,1,0)""", ACTIVE)


def job(db, key="job", order=None, status="pending"):
    run(db)
    query(db, """INSERT INTO paper_automation_jobs (id,run_id,book,symbol,interval,strategy,candle,cutoff,order_id,status)
                 VALUES (?,'run','live','AAPL','5m','x',?,?,?,?)""", key, key, ACTIVE, order, status)


def exiting(db, **own):
    """A managed position whose protective sell has no automation job."""
    run(db)
    row = dict(id="position", run="run", book="live", symbol="AAPL", code="AAPL", instrument="stock", venue="local", quantity=5,
               entry_price="100", exit_plan="{}", created_at=ACTIVE, opened_at=ACTIVE, status="exiting", **own)
    query(db, f"INSERT INTO automation_positions ({','.join(row)}) VALUES ({','.join('?' * len(row))})", *row.values())


def hold(db, shares):
    query(db, "UPDATE paper_accounts SET shares=?, cost_basis=? WHERE id='live'", shares, str(shares * 100))


def owner_token(db, login="owner@example.test"):
    """The default profile, which owns the built-in portfolio, now with a password."""
    profile = query(db, "SELECT profile_id FROM paper_portfolios WHERE id='live'")[0]["profile_id"]
    auth.create_account(db, auth.SignUp(display_name="Owner", login=login, password="Rudder!Lake7", profile_id=profile))
    return auth.create_session(db, profile)[0]


def other_token(db):
    other = auth.create_account(db, auth.SignUp(display_name="Other", login="other@example.test", password="Rudder!Lake7"))
    return auth.create_session(db, other["id"])[0]


@pytest.fixture
def desk(temp_db, monkeypatch):
    return Desk(temp_db, monkeypatch)


# --------------------------------------------------------------------------------------------- local paper: modify

def change(desk, order, **own):
    return paper.modify_manual(desk.db, "live", order["id"], **own)


@pytest.mark.parametrize("start, own, terms", [
    (dict(price="100"), dict(trigger_price="101.50"), (1, "limit", "101.5", None)),
    (dict(price="100", hours="extended"), dict(trigger_price=Decimal("99.125")), (1, "limit", "99.125", "extended")),
    (dict(price="100", hours="extended"), dict(hours="all_day"), (1, "limit", "100", "all_day")),
    (dict(price="100", hours="regular"), dict(order_type="stop", trigger_price=105), (1, "stop", "105", "regular")),
    (dict(price="100", hours="extended"), dict(order_type="market"), (1, "market", None, None)),
    (dict(order_type="stop", price="105"), dict(quantity=7), (7, "stop", "105", None)),
    (dict(order_type="market", price=None), dict(quantity=Decimal("4")), (4, "market", None, None)),
    (dict(order_type="market", price=None), dict(order_type="limit", trigger_price="90", hours="all_day"), (1, "limit", "90", "all_day")),
    (dict(price="100"), dict(quantity=3, order_type="stop", trigger_price="110", hours="regular"), (3, "stop", "110", "regular"))])
def test_every_term_of_a_pending_order_can_change(desk, start, own, terms):
    order = desk.order(**start)
    desk.at += timedelta(minutes=1)
    changed = change(desk, order, **own)
    assert tuple(changed[name] for name in ("quantity", "order_type", "trigger_price", "hours")) == terms
    assert (changed["id"], changed["status"], changed["request_id"]) == (order["id"], "pending", order["request_id"])
    assert query(desk.db, "SELECT * FROM paper_orders") == [changed]


def test_an_order_that_becomes_a_limit_order_trades_in_regular_hours_unless_told_otherwise(desk):
    """Without hours a limit order fills at any time. That is automation's own rule, not the owner's."""
    order = desk.order(order_type="market", price=None)
    assert change(desk, order, order_type="limit", trigger_price="100")["hours"] == "regular"
    assert desk.trade(99, EVENING) == ["pending"]
    assert desk.trade(99, NOON + timedelta(days=1)) == ["filled"]


def test_a_changed_order_never_fills_at_a_trade_from_before_the_change(desk):
    """At the new price the older trade would have filled it, but nobody had offered that price yet."""
    order = desk.order(price="90")
    assert desk.trade(95, NOON + timedelta(minutes=1)) == ["pending"]
    desk.at = NOON + timedelta(minutes=2)
    change(desk, order, trigger_price="96")
    paper.process_live_account(desk.db)
    assert desk.status() == ["pending"]
    late = dict(traded=NOON + timedelta(minutes=1, seconds=30), received=NOON + timedelta(minutes=3), kind="stock_snapshot")
    assert desk.trade(95, **late) == ["pending"], "a snapshot received later still repeats the older trade"
    assert desk.trade(95, NOON + timedelta(minutes=4)) == ["filled"]


@pytest.mark.parametrize("kind", ["stock_trade", "stock_snapshot"])
@pytest.mark.parametrize("own", [dict(order_type="market"), dict(trigger_price="96"), dict(order_type="stop", trigger_price="94")])
def test_a_delayed_trade_printed_before_the_change_never_fills_it(desk, kind, own):
    """It arrives after the change, in the same regular session."""
    order = desk.order(price="90", hours="regular")
    desk.at = NOON + timedelta(minutes=2)
    change(desk, order, **own)
    for seconds in (1, 119):
        printed = NOON + timedelta(seconds=seconds)
        assert desk.trade(95, printed, received=NOON + timedelta(minutes=2, seconds=seconds), kind=kind) == ["pending"]
    assert desk.trade(95, NOON + timedelta(minutes=5), kind=kind) == ["filled"]


@pytest.mark.parametrize("own", [dict(quantity=2), dict(order_type="limit", trigger_price="100")])
def test_a_changed_market_order_ignores_a_delayed_trade_from_just_before_the_close(desk, own):
    close = datetime(2026, 12, 15, 21, 0, tzinfo=UTC)
    desk.at = close - timedelta(seconds=30)
    order = desk.order(order_type="market", price=None)
    desk.at = close - timedelta(seconds=1)
    assert change(desk, order, **own)["reason"] == "Changed by user"
    assert desk.trade(99, close - timedelta(seconds=2), received=close + timedelta(seconds=3)) == ["pending"]
    assert desk.trade(99, NOON + timedelta(days=1)) == ["filled"]


def test_an_evening_change_to_a_market_order_waits_for_the_next_session(desk):
    order = desk.order(price="90", hours="regular")
    desk.at = EVENING
    change(desk, order, order_type="market")
    for minute in (1, 2):
        assert desk.trade(95, datetime(2026, 12, 15, 20, 59, tzinfo=UTC), received=EVENING + timedelta(minutes=minute)) == ["pending"]
    assert desk.trade(96, NOON + timedelta(days=1)) == ["filled"]


@pytest.mark.parametrize("hours, evening, night", [("extended", "filled", "filled"), ("all_day", "filled", "filled"),
                                                   ("regular", "pending", "pending")])
def test_new_hours_decide_when_the_order_fills(desk, hours, evening, night):
    order = desk.order(hours="regular" if hours != "regular" else "extended")
    change(desk, order, hours=hours)
    assert desk.trade(99, EVENING) == [evening]
    assert desk.trade(99, NIGHT) == [night]


def test_the_night_needs_24_hours(desk):
    order = desk.order(hours="regular")
    change(desk, order, hours="extended")
    assert desk.trade(99, NIGHT) == ["pending"]
    change(desk, order, hours="all_day")
    assert desk.trade(99, NIGHT + timedelta(minutes=5)) == ["filled"]


@pytest.mark.parametrize("start, own, why", [
    ({}, {}, "Choose what to change"),
    ({}, dict(order_type="stop"), "Enter a stop price"), (dict(order_type="market", price=None), dict(order_type="limit"), "Enter a limit price"),
    ({}, dict(order_type="market", trigger_price="1"), "do not take a trigger price"),
    (dict(order_type="market", price=None), dict(trigger_price="1"), "do not take a trigger price"),
    ({}, dict(trigger_price="0"), "positive price"), ({}, dict(trigger_price="-1"), "positive price"),
    ({}, dict(trigger_price="nan"), "positive price"), ({}, dict(trigger_price="1000000000"), "positive price"),
    ({}, dict(trigger_price="1.0000001"), "positive price"), ({}, dict(trigger_price="x"), "positive price"),
    ({}, dict(quantity=0), "whole number"), ({}, dict(quantity=Decimal("1.5")), "whole number"), ({}, dict(quantity=True), "whole number"),
    ({}, dict(quantity=-2), "whole number"), ({}, dict(quantity=1_000_001), "whole number"), ({}, dict(quantity="1e40"), "whole number"),
    ({}, dict(quantity="inf"), "whole number"), ({}, dict(order_type="stop_limit"), "market, limit or stop"),
    (dict(hours="extended"), dict(order_type="stop", trigger_price="105"), "regular hours only"),
    (dict(order_type="stop"), dict(hours="all_day"), "regular hours only"), ({}, dict(hours="overnight"), "Unknown trading hours"),
    (dict(order_type="market", price=None), dict(hours="extended"), "limit and stop orders")])
def test_a_bad_change_is_refused_and_changes_nothing(desk, start, own, why):
    order = desk.order(**start)
    desk.at += timedelta(minutes=1)
    before = query(desk.db, "SELECT * FROM paper_orders")
    with pytest.raises(ValueError, match=why):
        change(desk, order, **own)
    assert query(desk.db, "SELECT * FROM paper_orders") == before


def test_the_same_terms_change_nothing_and_keep_the_time(desk):
    order = desk.order(price="100", hours="extended")
    desk.at += timedelta(minutes=5)
    assert change(desk, order, quantity=1, order_type="limit", trigger_price="100.00", hours="extended") == order


def test_a_finished_order_cannot_change(desk):
    filled, cancelled = desk.order(price="100"), desk.order(price="50")
    desk.trade(99, NOON + timedelta(minutes=1))
    paper.cancel_manual(desk.db, "live", cancelled["id"])
    for order in (filled, cancelled):
        with pytest.raises(ValueError, match="no longer pending"):
            change(desk, order, trigger_price="101")
    with pytest.raises(ValueError, match="no longer pending"):
        paper.cancel_manual(desk.db, "live", filled["id"])
    with pytest.raises(ValueError, match="Choose a manual order"):
        change(desk, dict(id=999), quantity=2)


def test_a_retried_submission_after_a_change_never_makes_a_second_order(desk):
    order = desk.order(price="100", key="same")
    change(desk, order, quantity=5)
    assert desk.order(price="100", key="same")["quantity"] == 5
    change(desk, order, trigger_price="99")
    with pytest.raises(ValueError, match="different order"):
        desk.order(price="100", key="same")
    assert len(desk.status()) == 1


@pytest.mark.parametrize("quantity, others, why", [(10, 0, None), (11, 0, "fewer shares"), (6, 4, None), (7, 4, "already cover 4 of the 10"),
                                                  (4, 10, None)])
def test_a_larger_sale_stays_within_the_free_shares(desk, quantity, others, why):
    hold(desk.db, 10)
    order = desk.order("sell", 5, "limit", "120")
    if others:
        desk.order("sell", others, "stop", "80")
    if why:
        with pytest.raises(ValueError, match=why):
            change(desk, order, quantity=quantity)
    else:
        assert change(desk, order, quantity=quantity)["quantity"] == quantity


def test_only_the_price_of_a_second_exit_can_change_freely(desk):
    """A target and a stop for the same shares: neither price change sells more than before."""
    hold(desk.db, 10)
    target = desk.order("sell", 10, "limit", "120")
    desk.order("sell", 10, "stop", "80")
    assert change(desk, target, quantity=10, trigger_price="125")["trigger_price"] == "125"


def test_a_resized_close_order_is_a_plain_sale(desk):
    hold(desk.db, 10)
    order = desk.order("close", None, "limit", "120")
    assert change(desk, order, trigger_price="121")["action"] == "close"
    assert change(desk, order, quantity=4)["action"] == "sell"
    desk.trade(122, NOON + timedelta(minutes=5))
    assert (desk.status(), query(desk.db, "SELECT shares FROM paper_accounts WHERE id='live'")[0]["shares"]) == (["filled"], 6)


def test_automation_and_its_protective_exits_are_left_alone(desk):
    hold(desk.db, 5)
    entry, protective = desk.order(price="90"), desk.order("sell", 5, "market", None)
    job(desk.db, order=entry["id"])
    exiting(desk.db, exit_order=protective["id"])
    for order in (entry, protective):
        with pytest.raises(ValueError, match="Automation manages this order"):
            change(desk, order, quantity=1)
        with pytest.raises(ValueError, match="Automation manages this order"):
            paper.cancel_manual(desk.db, "live", order["id"])
    assert desk.status() == ["pending", "pending"]
    assert [row["manual"] for row in paper.paper_state(desk.db, "live", "AAPL")["orders"]] == [False, False]


def test_a_linked_book_uses_the_other_route(desk):
    order = desk.order()
    FakeWebull().link(desk.db)
    with pytest.raises(ValueError, match="Use the Webull paper modify route for this portfolio."):
        change(desk, order, quantity=2)


def test_cancel_is_atomic_and_can_be_repeated(desk):
    order = desk.order(price="50")
    with ThreadPoolExecutor(8) as pool:
        answers = list(pool.map(lambda _: paper.cancel_manual(desk.db, "live", order["id"]), range(8)))
    assert all(answer == answers[0] for answer in answers) and answers[0]["status"] == "cancelled"
    assert desk.trade(40, NOON + timedelta(minutes=1)) == ["rejected"], "no fill after the cancel"


def test_a_cancel_and_a_change_at_the_same_time_leave_one_clear_result(desk):
    order = desk.order(price="50")

    def act(index):
        try:
            return (paper.cancel_manual(desk.db, "live", order["id"]) if index % 2 else change(desk, order, quantity=index + 2))["status"]
        except ValueError as error:
            return str(error)
    with ThreadPoolExecutor(6) as pool:
        said = set(pool.map(act, range(6)))
    assert said <= {"cancelled", "pending", "This order is no longer pending."} and "cancelled" in said
    assert paper.paper_state(desk.db, "live", "AAPL")["orders"][0]["status"] == "cancelled"


# --------------------------------------------------------------------------------------------- local paper: route

def test_the_local_route_changes_one_order(desk):
    order, http = desk.order(price="100"), client(desk.db)
    path = f"/api/paper/orders/{order['id']}/modify"
    answer = http.post(path, json=dict(book="live", quantity=3, order_type="limit", trigger_price="99.5", hours="all_day"))
    assert answer.status_code == 200 and answer.json() == query(desk.db, "SELECT * FROM paper_orders")[0]
    refused = http.post(path, json=dict(book="live", order_type="stop"))
    assert (refused.status_code, refused.json()["detail"]) == (409, "Enter a stop price.")
    assert http.post("/api/paper/orders/999/modify", json=dict(book="live", quantity=1)).status_code == 409


@pytest.mark.parametrize("own", [{}, dict(trigger_price=None), dict(trigger_price=None, hours=None)])
def test_a_change_to_market_clears_the_price_and_the_hours(desk, own):
    order, http = desk.order(price="100", hours="extended"), client(desk.db)
    path = f"/api/paper/orders/{order['id']}/modify"
    assert http.post(path, json=dict(book="live", order_type="market", trigger_price="100")).status_code == 409
    changed = http.post(path, json=dict(book="live", order_type="market", **own)).json()
    assert (changed["order_type"], changed["trigger_price"], changed["hours"]) == ("market", None, None)


@pytest.mark.parametrize("own", [
    dict(hours="overnight"), dict(quantity=0), dict(quantity="x"), dict(quantity=1_000_001), dict(trigger_price=0), dict(trigger_price="NaN"),
    dict(trigger_price=1e10), dict(order_type="stop_limit"), dict(extra=1), dict(book="lv_0123456789abcdef"), dict(book=None)])
def test_the_local_route_checks_its_body(desk, own):
    order = desk.order()
    body = dict(dict(book="live", trigger_price="99"), **own)
    assert client(desk.db).post(f"/api/paper/orders/{order['id']}/modify", json=body).status_code == 422
    assert query(desk.db, "SELECT trigger_price FROM paper_orders") == [dict(trigger_price="100")]


def test_an_order_belongs_to_its_book(desk):
    order = desk.order()
    token = other_token(desk.db)
    theirs, = [row["id"] for row in query(desk.db, "SELECT id FROM paper_portfolios WHERE id<>'live'")]
    http = client(desk.db, token)
    for book in (theirs, str(uuid4())):
        answer = http.post(f"/api/paper/orders/{order['id']}/modify", json=dict(book=book, quantity=9))
        assert (answer.status_code, answer.json()["detail"]) == (409, "Choose a manual order in this portfolio.")
    assert query(desk.db, "SELECT quantity FROM paper_orders") == [dict(quantity=1)]


# ----------------------------------------------------------------------------------------------- Webull paper setup

@pytest.fixture
def broker(temp_db, monkeypatch):
    broker = FakeWebull()
    broker.link(temp_db)
    monkeypatch.setattr(venues, "sandbox", broker)
    monkeypatch.setattr(venues.options, "listed", lambda underlying, **own: [dict(symbol=OPTION)])
    monkeypatch.setattr(venues.options, "quotes", lambda db, codes: {code: dict(bid="2", ask="2.1") for code in codes})
    monkeypatch.setattr(venues.options, "executable", lambda quote, side: Decimal("2.1"))
    broker.db = temp_db
    return broker


def place(broker, ref="order-one", code="AAPL", side="BUY", qty=10, limit="100", **own):
    status, _ = venues.submit(broker.db, "live", code, len(code) > 15, side, qty, Decimal(limit), ref, **own)
    assert status == "submitted"
    venues.refresh(broker.db, "live")
    broker.calls.clear()
    return ref


def modify(broker, ref="order-one", **own):
    return venues.modify_manual_order(broker.db, "live", ref, **own)


def cancel(broker, ref="order-one", **own):
    return venues.cancel_manual_order(broker.db, "live", ref, **own)


def ticket(broker, ref="order-one"):
    row, = query(broker.db, "SELECT * FROM tickets WHERE id=?", ref)
    return row


def snapshot(broker):
    return json.loads(query(broker.db, "SELECT snapshot FROM sandbox_book")[0]["snapshot"])


def shown(broker, ref="order-one"):
    return next(order for order in snapshot(broker)["broker_orders"] if order["ref"] == ref)


def replaced(broker):
    return [body["modify_orders"][0] for _, _, body in broker.paths("orders/replace")]


# ------------------------------------------------------------------------------------------------- Webull: cancel

@pytest.mark.parametrize("code", ["AAPL", OPTION])
def test_a_cancel_goes_through_the_route_to_webull(broker, code):
    place(broker, code=code, limit="2" if code == OPTION else "100")
    answer = client(broker.db).post("/api/paper/webull/orders/order-one/cancel", json=dict(book="live"))
    assert answer.status_code == 200 and answer.json() == dict(
        ref="order-one", status="cancel_requested", message="Webull reports the order as cancelled.")
    assert [body for _, _, body in broker.paths("orders/cancel")] == [dict(account_id=KEY, client_order_id="order-one")]
    assert (ticket(broker)["status"], shown(broker)["status"], snapshot(broker)["open_order_keys"]) == ("cancelled", "cancelled", [])


def test_a_cancel_that_webull_only_took_is_not_shown_as_done(broker):
    place(broker)
    broker.after["orders/cancel"] = None
    broker.before["orders/get"] = lambda: broker.orders["order-one"].update(status="SUBMITTED")
    answer = cancel(broker)
    assert answer["status"] == "cancel_requested" and "can still fill" in answer["message"]
    assert (ticket(broker)["status"], shown(broker)["status"]) == ("submitted", "submitted")


def test_a_fill_that_beats_the_cancel_is_kept(broker):
    place(broker)
    broker.before["orders/cancel"] = lambda: broker.fill("order-one", 4, 99)
    cancel(broker)
    row = shown(broker)
    assert (row["status"], row["filled_qty"], row["price"]) == ("cancelled", "4", "99")
    assert snapshot(broker)["position_details"][0]["shares"] == 4


def test_a_complete_fill_that_beats_the_cancel_is_reported(broker):
    place(broker)
    broker.before["orders/cancel"] = lambda: broker.fill("order-one", 10, 99)
    assert cancel(broker)["message"] == "The order is already filled."
    assert (ticket(broker)["status"], snapshot(broker)["position_details"][0]["shares"]) == ("filled", 10)


@pytest.mark.parametrize("error, words, reads", [
    (refusal("Cancel not allowed for fixture-account"), 'Webull refused the request. The order was not cancelled. It says: "Cancel not allowed for', True),
    (refusal("bad", 400), "refused the request", True), (webull.WebullError("invalid", 422), "may still take effect", True),
    (webull.WebullError("limited", 429), "request limit was reached. The order was not cancelled", False),
    (webull.WebullError("unauthorized", 401), "sign-in", False), (webull.WebullError("unavailable", sent=False), "could not be reached", False),
    (webull.WebullError("unavailable", 500), "may still take effect", True), (webull.WebullError("unavailable"), "may still take effect", True)])
def test_a_failed_cancel_is_told_and_nothing_is_made_up(broker, error, words, reads):
    place(broker)
    broker.fail["orders/cancel"] = [error]
    with pytest.raises(ValueError) as raised:
        cancel(broker)
    assert words in str(raised.value) and KEY not in str(raised.value)
    assert bool(broker.paths("orders/get")) == reads
    assert (ticket(broker)["status"], shown(broker)["status"], len(broker.paths("orders/cancel"))) == ("submitted", "submitted", 1)


def test_a_cancel_whose_answer_was_lost_is_found(broker):
    place(broker)
    broker.after["orders/cancel"] = webull.WebullError("unavailable")
    assert cancel(broker)["message"] == "Webull reports the order as cancelled."


def test_a_refused_cancel_of_a_filled_order_says_so(broker):
    place(broker)

    def race():
        broker.fill("order-one", 10, 99)
        raise refusal("The order can not be cancelled")
    broker.before["orders/cancel"] = race
    with pytest.raises(ValueError, match="not be cancelled\" The order is already filled."):
        cancel(broker)
    assert ticket(broker)["status"] == "filled"


def test_a_failed_read_after_the_cancel_does_not_hide_it(broker):
    place(broker)
    broker.fail["orders/get"] = [webull.WebullError("limited", 429)]
    broker.fail["assets/balances/get"] = [webull.WebullError("limited", 429)]
    assert cancel(broker)["status"] == "cancel_requested"
    assert ticket(broker)["status"] == "submitted", "only Webull's report ends an order"
    venues.refresh(broker.db, "live")
    assert ticket(broker)["status"] == "cancelled"


def test_the_background_cancel_reports_failure_and_never_raises(broker):
    place(broker)
    broker.fail["orders/cancel"] = [webull.WebullError("limited", 429)]
    assert venues.cancel_order(broker.db, "live", "order-one") is False
    venues._account_keys.clear()
    broker.fail["accounts/list"] = [webull.WebullError("unavailable", 503)]
    assert venues.cancel_order(broker.db, "live", "order-one") is False
    assert venues.cancel_order(broker.db, "live", "order-one") is True


# ------------------------------------------------------------------------------------------------- Webull: modify

@pytest.mark.parametrize("own, sent", [
    (dict(limit_price="99.5"), dict(order_type="LIMIT", time_in_force="DAY", limit_price="99.5")),
    (dict(quantity=12), dict(order_type="LIMIT", time_in_force="DAY", limit_price="100", quantity="12")),
    (dict(quantity=10, time_in_force="GTC"), dict(order_type="LIMIT", time_in_force="GTC", limit_price="100")),
    (dict(order_type="market"), dict(order_type="MARKET", time_in_force="DAY")),
    (dict(order_type="STOP_LOSS", stop_price="105"), dict(order_type="STOP_LOSS", time_in_force="DAY", stop_price="105")),
    (dict(order_type="stop_limit", stop_price="105", limit_price="106"),
     dict(order_type="STOP_LOSS_LIMIT", time_in_force="DAY", limit_price="106", stop_price="105")),
    (dict(limit_price="98", hours="regular"), dict(order_type="LIMIT", time_in_force="DAY", limit_price="98"))])
def test_a_stock_change_sends_only_documented_fields(broker, own, sent):
    broker.shares["AAPL"] = (12, 100)
    place(broker, side="SELL" if own.get("order_type") in ("market", "STOP_LOSS") else "BUY")
    answer = modify(broker, **own)
    assert (answer["ref"], answer["status"]) == ("order-one", "replace_requested")
    assert replaced(broker) == [dict(sent, client_order_id="order-one")]
    names = [path for path, _, _ in broker.calls]
    assert names.index("orders/get") < names.index("orders/replace"), "the current terms are read first"
    row = shown(broker)
    assert row["order_type"] == venues.FROM_ORDER_TYPE[sent["order_type"]]
    assert row.get("limit_price") == sent.get("limit_price") and row.get("stop_price") == sent.get("stop_price")
    assert (ticket(broker)["qty"], ticket(broker)["status"]) == (int(sent.get("quantity", 10)), "submitted")
    if "limit_price" in sent:
        assert ticket(broker)["price"] == sent["limit_price"]


def test_stop_orders_change_through_the_route(broker):
    broker.shares["AAPL"] = (10, 100)
    place(broker, side="SELL", limit="120")
    http, path = client(broker.db), "/api/paper/webull/orders/order-one/modify"
    steps = [dict(order_type="stop", stop_price="90"), dict(stop_price="91"), dict(order_type="STOP_LOSS_LIMIT", limit_price="90.5"),
             dict(stop_price="92.25"), dict(order_type="limit", limit_price="119", time_in_force="gtc")]
    for step in steps:
        answer = http.post(path, json=dict(book="live", **step))
        assert (answer.status_code, answer.json()["status"]) == (200, "replace_requested"), answer.text
    assert [tuple(item.get(name) for name in ("order_type", "limit_price", "stop_price", "time_in_force")) for item in replaced(broker)] == [
        ("STOP_LOSS", None, "90", "DAY"), ("STOP_LOSS", None, "91", "DAY"), ("STOP_LOSS_LIMIT", "90.5", "91", "DAY"),
        ("STOP_LOSS_LIMIT", "90.5", "92.25", "DAY"), ("LIMIT", "119", None, "GTC")]
    assert http.post("/api/paper/webull/orders/order-one/cancel", json=dict(book="live")).status_code == 200
    assert ticket(broker)["status"] == "cancelled"


@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("filled", [0, 1])
def test_an_option_order_is_never_changed_in_place(broker, side, filled):
    """Its leg must name a size, and Webull does not say whether that counts contracts that filled in the meantime."""
    broker.shares[OPTION] = (2, 2)
    place(broker, code=OPTION, side=side, qty=2, limit="2")
    if filled:
        broker.fill("order-one", filled, 2)
    before = query(broker.db, "SELECT * FROM tickets")
    http = client(broker.db)
    for own in (dict(limit_price="2.05"), dict(quantity=3), dict(quantity=1), dict(time_in_force="GTC"), dict(order_type="market")):
        answer = http.post("/api/paper/webull/orders/order-one/modify", json=dict(book="live", **own))
        assert (answer.status_code, answer.json()["detail"]) == (
            409, "Webull option orders cannot be modified safely in place. Cancel and place a new order.")
    assert not broker.calls and query(broker.db, "SELECT * FROM tickets") == before and venues.PENDING not in snapshot(broker)
    assert http.post("/api/paper/webull/orders/order-one/cancel", json=dict(book="live")).status_code == 200
    assert ticket(broker)["status"] == "cancelled"


@pytest.mark.parametrize("side, own, why", [
    ("BUY", {}, "Choose what to change"), ("BUY", dict(limit_price="100"), "already has these terms"),
    ("BUY", dict(quantity=0), "whole quantity"), ("BUY", dict(quantity=1.0), "whole quantity"), ("BUY", dict(quantity=True), "whole quantity"),
    ("BUY", dict(quantity=1_000_001), "whole quantity"), ("BUY", dict(order_type="TRAILING_STOP_LOSS"), "Choose a market"),
    ("BUY", dict(limit_price="0"), "Invalid limit price"), ("BUY", dict(limit_price="nan"), "Invalid limit price"),
    ("BUY", dict(limit_price="100.001"), "multiple of 0.01"), ("BUY", dict(limit_price="0.12345"), "multiple of 0.0001"),
    ("BUY", dict(limit_price="2000000"), "Invalid limit price"), ("BUY", dict(stop_price="90"), "limit order takes no stop price"),
    ("BUY", dict(order_type="market", limit_price="1"), "market order takes no limit price"),
    ("BUY", dict(order_type="stop"), "Enter a stop price"), ("BUY", dict(order_type="stop_limit", stop_price="101"), "cannot be below"),
    ("SELL", dict(order_type="stop_limit", stop_price="99"), "cannot be above"), ("BUY", dict(time_in_force="IOC"), "DAY or GTC"),
    ("SELL", dict(order_type="market", time_in_force="GTC"), "one day only"),
    ("BUY", dict(order_type="market"), "no highest price"), ("BUY", dict(order_type="stop", stop_price="101"), "no highest price"),
    ("BUY", dict(hours="extended"), "Webull cannot change the trading hours of a working order. Cancel it and place a new one."),
    ("BUY", dict(quantity=1000), "buying power"), ("BUY", dict(limit_price="5000"), "buying power"), ("SELL", dict(quantity=11), "holdings")])
def test_a_bad_stock_change_never_reaches_webull(broker, side, own, why):
    broker.shares["AAPL"] = (10, 100)
    place(broker, side=side)
    before = dict(broker.orders["order-one"])
    with pytest.raises(ValueError, match=why):
        modify(broker, **own)
    assert not replaced(broker) and broker.orders["order-one"] == before
    assert (ticket(broker)["qty"], ticket(broker)["price"], ticket(broker)["status"]) == (10, "100", "submitted")


@pytest.mark.parametrize("hours", ["extended", "all_day"])
def test_an_order_outside_regular_hours_keeps_its_hours(broker, hours):
    place(broker, hours=hours)
    modify(broker, limit_price="99", hours=hours)
    assert "support_trading_session" not in replaced(broker)[0] and shown(broker)["hours"] == hours
    with pytest.raises(ValueError, match="cannot change the trading hours"):
        modify(broker, hours="regular")
    for own in (dict(order_type="market"), dict(order_type="stop", stop_price="105")):
        with pytest.raises(ValueError, match="Only a limit order works outside regular hours"):
            modify(broker, **own)
    assert len(replaced(broker)) == 1


def test_a_partly_filled_stock_order_can_only_change_its_price(broker):
    place(broker)
    broker.fill("order-one", 4, 100)
    for quantity in (3, 8, 12):
        with pytest.raises(ValueError, match="Part of this order has filled"):
            modify(broker, quantity=quantity)
    modify(broker, quantity=10, limit_price="101")
    assert "quantity" not in replaced(broker)[0]
    row = shown(broker)
    assert (row["status"], row["filled_qty"], row["qty"], row["limit_price"]) == ("partially_filled", "4", "10", "101")


def test_an_unstated_fill_stops_a_new_size_only(broker):
    place(broker)
    broker.orders["order-one"]["filled_quantity"] = None
    with pytest.raises(ValueError, match="did not state how much of this order has filled"):
        modify(broker, quantity=8)
    assert not replaced(broker)
    modify(broker, limit_price="99", quantity=10)
    assert "quantity" not in replaced(broker)[0]


def test_a_partial_fill_that_beats_the_change_is_kept(broker):
    place(broker)
    broker.before["orders/replace"] = lambda: broker.fill("order-one", 4, 100)
    modify(broker, limit_price="101")
    assert (shown(broker)["status"], shown(broker)["filled_qty"], ticket(broker)["price"]) == ("partially_filled", "4", "101")
    assert snapshot(broker)["position_details"][0]["shares"] == 4
    broker.fill("order-one", 6, 101)
    venues.refresh(broker.db, "live")
    assert (ticket(broker)["status"], snapshot(broker)["position_details"][0]["shares"]) == ("filled", 10)


def test_a_complete_fill_that_beats_the_change_is_reported_with_its_own_terms(broker):
    place(broker)
    broker.before["orders/replace"] = lambda: broker.fill("order-one", 10, 100)
    with pytest.raises(ValueError, match="Webull refused the request. The order was not changed.*The order is already filled."):
        modify(broker, limit_price="101", quantity=12)
    assert (ticket(broker)["status"], ticket(broker)["qty"], ticket(broker)["price"]) == ("filled", 10, "100")


@pytest.mark.parametrize("error, words", [
    (refusal("Price outside the band for fixture-account"), 'It says: "Price outside the band for'), (refusal("no", 400), "refused the request"),
    (webull.WebullError("forbidden", 403), "refused the request"), (webull.WebullError("limited", 429), "request limit"),
    (webull.WebullError("unauthorized", 401), "sign-in"), (webull.WebullError("unavailable", sent=False), "could not be reached")])
def test_a_refused_change_leaves_the_order_as_it_was(broker, error, words):
    place(broker)
    broker.fail["orders/replace"] = [error]
    with pytest.raises(ValueError) as raised:
        modify(broker, limit_price="99")
    text = str(raised.value)
    assert words in text and "The order was not changed." in text and KEY not in text
    assert (ticket(broker)["price"], ticket(broker)["status"], shown(broker)["limit_price"]) == ("100", "submitted", "100")


LOST = [webull.WebullError("unavailable"), webull.WebullError("unavailable", 500), webull.WebullError("invalid", 422)]


@pytest.mark.parametrize("error", LOST)
def test_an_unanswered_change_that_webull_reports_is_done(broker, error):
    place(broker)
    broker.after["orders/replace"] = error
    assert modify(broker, limit_price="99", quantity=11)["message"] == "Webull reports the new terms."
    assert (ticket(broker)["qty"], ticket(broker)["price"], ticket(broker)["status"]) == (11, "99", "submitted")
    assert modify(broker, limit_price="98")["status"] == "replace_requested"


def list_order(broker, ref="order-one"):
    """The order as the page gets it."""
    with paper.transaction(broker.db) as c:
        page = dict(id="live", position_details=[])
        venues.decorate(c, page)
    assert venues.PENDING not in page
    return next(order for order in page["tickets"] if order["ref"] == ref)


@pytest.mark.parametrize("error", [*LOST, None])
@pytest.mark.parametrize("elsewhere", [False, True])
def test_old_terms_never_settle_a_change(broker, monkeypatch, error, elsewhere):
    """Webull keeps reporting the order as it was, after a lost answer or one that says it took the change. That is so
    for an order placed elsewhere too, which has no ticket of its own."""
    place(broker)
    if elsewhere:
        query(broker.db, "DELETE FROM tickets")
    held = {}

    def slow(path, params, body=None):
        if path != "orders/replace":
            return broker(path, params, body)
        broker.calls.append((path, params, json.loads(body)))
        held["body"] = body
        if error:
            raise error
        return {"client_order_id": "order-one"}
    monkeypatch.setattr(venues, "sandbox", slow)
    if error:
        with pytest.raises(ValueError, match="The change may still take effect. The order stays unconfirmed"):
            modify(broker, limit_price="99", quantity=11)
    else:
        assert "The order stays unconfirmed" in modify(broker, limit_price="99", quantity=11)["message"]
    for _ in range(3):
        assert (ticket(broker)["qty"], ticket(broker)["price"], ticket(broker)["status"]) == (10, "100", "unconfirmed")
        assert list_order(broker)["status"] == "unconfirmed"
        with paper.transaction(broker.db) as c:
            assert "order-on" in venues.lost_order_refusal(c, "live"), "no automated entry while the size is unknown"
        asked = len(broker.calls)
        with pytest.raises(ValueError, match="has not reported your last change"):
            modify(broker, limit_price="98")
        assert len(broker.calls) == asked
        venues.refresh(broker.db, "live")
        assert venues.check_order(broker.db, "live", "order-one") == "unconfirmed"

    broker("orders/replace", {}, held["body"])      # now it takes effect
    venues.refresh(broker.db, "live")
    assert (ticket(broker)["qty"], ticket(broker)["price"], ticket(broker)["status"]) == (11, "99", "submitted")
    assert venues.PENDING not in snapshot(broker) and list_order(broker)["status"] == "submitted"
    monkeypatch.setattr(venues, "sandbox", broker)
    modify(broker, limit_price="98")
    assert ticket(broker)["price"] == "98"


@pytest.mark.parametrize("own", [dict(limit_price="99"), dict(quantity=11), dict(time_in_force="GTC"), dict(order_type="stop_limit", stop_price="100")])
def test_every_changed_term_must_be_reported(broker, own):
    place(broker)
    broker.fail["orders/replace"] = [webull.WebullError("unavailable")]
    with pytest.raises(ValueError, match="stays unconfirmed"):
        modify(broker, **own)
    order = broker.orders["order-one"]
    reported = dict(limit_price="99", total_quantity="11", time_in_force="GTC", order_type="STOP_LOSS_LIMIT", stop_price="100")
    key = {"quantity": "total_quantity"}.get(next(iter(own)), next(iter(own)))
    for name, value in reported.items():
        if name not in (key, "stop_price" if key == "order_type" else key):
            kept, order[name] = order.get(name), value
            assert venues.check_order(broker.db, "live", "order-one") == "unconfirmed", name
            order[name] = kept
    order.update({name: reported[name] for name in ([key, "stop_price"] if key == "order_type" else [key])})
    assert venues.check_order(broker.db, "live", "order-one") == "submitted"


def test_a_change_of_the_type_alone_must_be_reported(broker):
    broker.shares["AAPL"] = (10, 100)
    place(broker, side="SELL", limit="120")
    broker.fail["orders/replace"] = [webull.WebullError("unavailable")]
    with pytest.raises(ValueError, match="stays unconfirmed"):
        modify(broker, order_type="market")
    assert venues.check_order(broker.db, "live", "order-one") == "unconfirmed"
    broker.orders["order-one"]["order_type"] = "MARKET"
    assert venues.check_order(broker.db, "live", "order-one") == "submitted"


def test_an_open_change_of_an_old_order_still_stops_new_entries(broker):
    """A GTC order can be older than the week the other unanswered orders are looked for."""
    place(broker)
    query(broker.db, "UPDATE tickets SET submitted='2026-01-05T15:00:00+00:00'")
    broker.fail["orders/replace"] = [webull.WebullError("unavailable")]
    with pytest.raises(ValueError, match="stays unconfirmed"):
        modify(broker, limit_price="99")
    with paper.transaction(broker.db) as c:
        assert "was never reported in full" in venues.lost_order_refusal(c, "live")
    cancel(broker)
    with paper.transaction(broker.db) as c:
        assert venues.lost_order_refusal(c, "live") is None


def test_a_report_from_before_the_change_proves_nothing_even_with_its_terms(broker):
    """Back to an earlier price: a read that began before the write still shows that price."""
    place(broker)
    early = venues._orders(broker._group("order-one"), venues.now())[0]
    modify(broker, limit_price="99")
    broker.fail["orders/replace"] = [webull.WebullError("unavailable")]
    with pytest.raises(ValueError, match="stays unconfirmed"):
        modify(broker, limit_price="100")
    with paper.transaction(broker.db) as c:
        assert venues._apply_order(c, "live", early) == "unconfirmed"
        assert venues._apply_order(c, "live", dict(early, read_at=None)) == "unconfirmed"
        assert venues._apply_order(c, "live", dict(early, read_at=venues.now())) == "submitted"


@pytest.mark.parametrize("end, status", [("fill", "filled"), ("cancel", "cancelled"), ("lost", "uncertain")])
@pytest.mark.parametrize("elsewhere", [False, True])
def test_the_end_of_the_order_settles_a_change_with_webulls_terms(broker, end, status, elsewhere):
    place(broker)
    if elsewhere:
        query(broker.db, "DELETE FROM tickets")
    broker.fail["orders/replace"] = [webull.WebullError("unavailable")]
    with pytest.raises(ValueError, match="stays unconfirmed"):
        modify(broker, limit_price="99", quantity=11)
    if end == "fill":
        broker.fill("order-one", 10, 100)
    else:
        broker.orders["order-one"].update(status="CANCELLED", filled_quantity="0" if end == "cancel" else None)
    venues.refresh(broker.db, "live")
    assert (ticket(broker)["qty"], ticket(broker)["price"], ticket(broker)["status"]) == (10, "100", status)
    assert (venues.PENDING in snapshot(broker)) == (end == "lost")


@pytest.mark.parametrize("elsewhere", [False, True])
def test_an_order_with_an_open_change_can_still_be_cancelled(broker, elsewhere):
    """Webull showed it working before the change, and a cancel only lowers the risk."""
    place(broker)
    if elsewhere:
        query(broker.db, "DELETE FROM tickets")
    broker.fail["orders/replace"] = [webull.WebullError("unavailable")]
    with pytest.raises(ValueError, match="You can still cancel it"):
        modify(broker, limit_price="99")
    assert cancel(broker)["message"] == "Webull reports the order as cancelled."
    assert ticket(broker)["status"] == "cancelled" and venues.PENDING not in snapshot(broker)


def test_the_change_is_on_record_before_it_is_sent(broker):
    """A crash during the request leaves the fence."""
    place(broker)
    query(broker.db, "DELETE FROM tickets")
    seen = []

    def crash():
        seen.append((ticket(broker)["status"], snapshot(broker)[venues.PENDING]["order-one"]["limit_price"]))
        venues.refresh(broker.db, "live")       # the monitor polls while the request is on its way
        seen.append(ticket(broker)["status"])
        raise KeyboardInterrupt
    broker.before["orders/replace"] = crash
    with pytest.raises(KeyboardInterrupt):
        modify(broker, limit_price="99")
    assert seen == [("unconfirmed", "99"), "unconfirmed"] and ticket(broker)["status"] == "unconfirmed"


def test_a_ref_of_another_book_is_never_taken_over(broker):
    place(broker)
    other_token(broker.db)
    theirs, = [row["id"] for row in query(broker.db, "SELECT id FROM paper_portfolios WHERE id<>'live'")]
    query(broker.db, "UPDATE tickets SET book=?", theirs)
    with pytest.raises(ValueError, match="Nothing was sent"):
        modify(broker, limit_price="99")
    assert not replaced(broker) and (ticket(broker)["book"], ticket(broker)["status"]) == (theirs, "submitted")
    assert venues.PENDING not in snapshot(broker)


# ------------------------------------------------------------------------------------------------- Webull: sizing

def working(broker, ref, code="AAPL", side="SELL", qty=5, filled=0, status="SUBMITTED", **own):
    """An order Webull has and this app did not send."""
    broker.orders[ref] = dict(client_order_id=ref, code=code, symbol=code, option_symbol=None, instrument_type="EQUITY", side=side,
                              total_quantity=str(qty), filled_quantity=str(filled), filled_price=None, filled_time_at=None, place_time_at=None,
                              limit_price="120", status=status, order_type="LIMIT", time_in_force="DAY", **own)


@pytest.mark.parametrize("others, quantity, fits", [
    ([], 10, True), ([], 11, False), ([dict(qty=5)], 5, None), ([dict(qty=5)], 6, False), ([dict(qty=3)], 7, True), ([dict(qty=3)], 8, False),
    ([dict(qty=6, filled=2, status="PARTIAL_FILLED")], 6, True), ([dict(qty=6, filled=2, status="PARTIAL_FILLED")], 7, False),
    ([dict(qty=2), dict(qty=2)], 6, True), ([dict(qty=2), dict(qty=2)], 7, False), ([dict(qty=9, code="MSFT")], 10, True),
    ([dict(qty=9, side="BUY")], 10, True), ([dict(qty=9, status="CANCELLED")], 10, True)])
def test_a_larger_sale_leaves_other_open_sells_their_shares(broker, others, quantity, fits):
    """The other orders reached Webull after the last list was saved."""
    broker.shares["AAPL"] = (10, 100)
    place(broker, side="SELL", qty=5, limit="120")
    for index, own in enumerate(others):
        working(broker, f"other-{index}", **own)
    if fits:
        modify(broker, quantity=quantity)
        assert broker.orders["order-one"]["total_quantity"] == str(quantity)
        return
    with pytest.raises(ValueError, match="already has these terms" if fits is None else "Insufficient Webull holdings"):
        modify(broker, quantity=quantity)
    assert not replaced(broker)


def test_the_holdings_are_read_now_and_not_taken_from_the_last_list(broker):
    broker.shares["AAPL"] = (10, 100)
    place(broker, side="SELL", qty=5, limit="120")
    broker.shares["AAPL"] = (6, 100)        # sold elsewhere since
    with pytest.raises(ValueError, match="holds 6"):
        modify(broker, quantity=7)
    broker.shares["AAPL"] = (20, 100)
    modify(broker, quantity=15)
    names = [path for path, _, _ in broker.calls]
    assert names.index("assets/positions/list") < names.index("orders/replace")


@pytest.mark.parametrize("status, qty, fits", [("unconfirmed", 5, False), ("uncertain", 5, False), ("submitted", 5, False), ("cancelled", 5, True),
                                               ("unconfirmed", 1, True)])
def test_a_sell_webull_has_not_listed_counts_too(broker, status, qty, fits):
    broker.shares["AAPL"] = (10, 100)
    place(broker, side="SELL", qty=5, limit="120")
    query(broker.db, "INSERT INTO tickets VALUES ('unseen','live','AAPL','SELL',?,'120',?,?,NULL)", qty, status, ACTIVE)
    if fits:
        modify(broker, quantity=6)
    else:
        with pytest.raises(ValueError, match="other open sell orders cover 5"):
            modify(broker, quantity=6)


def test_another_sell_that_is_growing_counts_with_its_new_size(broker):
    broker.shares["AAPL"] = (10, 100)
    place(broker, side="SELL", qty=2, limit="120")
    working(broker, "other-one", qty=2)
    venues.refresh(broker.db, "live")
    broker.fail["orders/replace"] = [webull.WebullError("unavailable")]
    with pytest.raises(ValueError, match="stays unconfirmed"):
        modify(broker, "other-one", quantity=7)
    with pytest.raises(ValueError, match="other open sell orders cover 7"):
        modify(broker, quantity=4)
    modify(broker, quantity=3)


def test_an_open_sell_of_unknown_size_stops_a_larger_sale(broker):
    broker.shares["AAPL"] = (10, 100)
    place(broker, side="SELL", qty=2, limit="120")
    working(broker, "other-one")
    broker.orders["other-one"]["total_quantity"] = None
    with pytest.raises(ValueError, match="size of another open sell order"):
        modify(broker, quantity=3)
    modify(broker, limit_price="121")


@pytest.mark.parametrize("kind, field", [("MARKET", None), ("STOP_LOSS", "stop_price"), ("LIMIT", None)])
def test_a_buy_without_a_known_price_pays_its_whole_new_cost(broker, kind, field):
    """$10,000 against $100: the order it replaces reserves nothing that is known."""
    place(broker, qty=100, limit="100")
    broker.orders["order-one"].update(order_type=kind, limit_price=None, **({field: "100"} if field else {}))
    broker.cash = "100"
    with pytest.raises(ValueError, match="buying power"):
        modify(broker, order_type="limit", limit_price="100")
    assert not replaced(broker)
    broker.cash = "10000"
    modify(broker, order_type="limit", limit_price="100")


@pytest.mark.parametrize("cash, own, fits", [
    ("1000", dict(quantity=20), False), ("2000", dict(quantity=20), True), ("1010", dict(limit_price="101"), True),
    ("1009", dict(limit_price="101"), False), ("0", dict(limit_price="99"), True), ("0", dict(quantity=9), True),
    ("0", dict(quantity=5, limit_price="200", time_in_force="GTC"), True), ("0", dict(quantity=6, limit_price="200"), False)])
def test_a_buy_is_paid_from_the_account_as_it_is_now(broker, cash, own, fits):
    place(broker)
    broker.cash = cash
    if fits:
        assert modify(broker, **own)["status"] == "replace_requested"
    else:
        with pytest.raises(ValueError, match="buying power"):
            modify(broker, **own)
        assert not replaced(broker)


def test_what_other_orders_reserve_is_not_spent_twice(broker):
    """The cash would do, but only the difference to the replaced order is free."""
    place(broker)
    broker.power = "99"
    with pytest.raises(ValueError, match="buying power"):
        modify(broker, limit_price="110")
    broker.power = "100"
    modify(broker, limit_price="110")


def test_a_partly_filled_buy_pays_for_what_is_left(broker):
    place(broker)
    broker.fill("order-one", 6, 100)
    broker.cash = "400"
    with pytest.raises(ValueError, match="buying power"):
        modify(broker, limit_price="100.01")
    broker.cash = "404"
    modify(broker, limit_price="101")


def lose(broker, path="orders/replace"):
    """The next request gets no answer and Webull does not list its effect."""
    broker.fail[path] = [webull.WebullError("unavailable")]


def grow(broker, ref, quantity):
    """A larger order that Webull has not reported yet."""
    lose(broker)
    with pytest.raises(ValueError, match="stays unconfirmed"):
        modify(broker, ref, quantity=quantity)


def test_changed_buys_on_every_symbol_share_one_buying_power(broker):
    for ref, code in (("order-one", "AAPL"), ("order-two", "MSFT"), ("order-three", "XOM")):
        place(broker, ref, code=code, qty=1)
    broker.power = "350"
    grow(broker, "order-two", 2)
    grow(broker, "order-three", 2)
    with pytest.raises(ValueError, match="buying power. Other buy orders Webull has not confirmed yet may need 200"):
        modify(broker, quantity=3)
    modify(broker, limit_price="99")        # spends nothing more
    modify(broker, quantity=2)
    assert len(replaced(broker)) == 4


def test_a_new_order_leaves_changed_buys_their_buying_power(broker):
    place(broker, qty=1)
    broker.power = "250"
    grow(broker, "order-one", 3)
    with pytest.raises(ValueError, match="Insufficient Webull paper buying power"):
        venues.submit(broker.db, "live", "MSFT", False, "BUY", 1, Decimal(100), "order-two")
    assert not broker.paths("orders/place")
    broker.power = "300"
    place(broker, "order-two", code="MSFT", qty=1)


def test_an_unanswered_new_order_counts_too(broker):
    place(broker, qty=1)
    lose(broker, "orders/place")
    assert venues.submit(broker.db, "live", OPTION, True, "BUY", 1, Decimal("2.10"), "order-two")[0] == "unconfirmed"
    broker.power = "309"
    with pytest.raises(ValueError, match="may need 210"):
        modify(broker, quantity=2)
    broker.power = "310"
    modify(broker, quantity=2)


def test_a_change_settled_by_the_same_account_read_still_counts(broker):
    """Webull's balance can be older than the order list that comes after it."""
    place(broker, qty=1)
    place(broker, "order-two", code="MSFT", qty=1)
    broker.power = "100"
    grow(broker, "order-two", 2)
    broker.orders["order-two"]["total_quantity"] = "2"
    with pytest.raises(ValueError, match="may need 100"):
        modify(broker, quantity=2)
    assert ticket(broker, "order-two")["status"] == "submitted" and venues.PENDING not in snapshot(broker)
    modify(broker, quantity=2)              # now read after the change was on Webull's list


def test_two_larger_buys_at_once_cannot_spend_the_same_money(broker, monkeypatch):
    """Both would read $100 before either is on record. The one that comes first is held at Webull until the other is over."""
    place(broker, qty=1)
    place(broker, "order-two", code="MSFT", qty=1)
    broker.power = "100"
    both, over = Barrier(2), Event()

    def slow(path, params, body=None):
        if path == "assets/balances/get":
            try:
                both.wait(timeout=0.5)
            except BrokenBarrierError:
                pass
        if path == "orders/replace":
            over.wait(timeout=5)
        return broker(path, params, body)

    def larger(ref):
        try:
            return modify(broker, ref, quantity=2)["status"]
        except ValueError as error:
            return str(error)
        finally:
            over.set()

    monkeypatch.setattr(venues, "sandbox", slow)
    with ThreadPoolExecutor(max_workers=2) as pool:
        answers = sorted(pool.map(larger, ("order-one", "order-two")))
    assert answers[1] == "replace_requested" and answers[0].startswith("Insufficient Webull paper buying power."), answers
    assert len(replaced(broker)) == 1


@pytest.mark.parametrize("power, fits", [("199", False), ("200", True)])
@pytest.mark.parametrize("other", ["change", "order"])
def test_a_buy_that_was_checked_first_is_checked_again_after_another_one(broker, other, power, fits):
    """The other purchase goes out while this one waits for its preview."""
    place(broker, qty=1)
    broker.power = power

    def meanwhile():
        if other == "change":
            grow(broker, "order-one", 2)
        else:
            lose(broker, "orders/place")
            assert venues.submit(broker.db, "live", "XOM", False, "BUY", 1, Decimal(100), "order-three")[0] == "unconfirmed"

    broker.before["orders/preview"] = meanwhile
    send = lambda: venues.submit(broker.db, "live", "MSFT", False, "BUY", 1, Decimal(100), "order-two")
    if fits:
        assert send()[0] == "submitted"
    else:
        with pytest.raises(ValueError, match="Insufficient Webull paper buying power"):
            send()
    assert ("order-two" in broker.orders) == fits
    assert len(query(broker.db, "SELECT id FROM tickets WHERE id='order-two'")) == fits


@pytest.mark.parametrize("path", ["accounts/list", "assets/balances/get", "assets/positions/list", "orders/open-orders/list"])
@pytest.mark.parametrize("error, words", [(webull.WebullError("limited", 429), "Nothing was sent"), (webull.WebullError("unavailable"), "so nothing was sent"),
                                          (ValueError("Malformed"), "not be read completely, so nothing was sent")])
def test_without_a_whole_account_read_nothing_is_sent(broker, path, error, words):
    place(broker)
    broker.fail[path] = [error]
    with pytest.raises(ValueError, match=words):
        modify(broker, limit_price="99")
    assert not replaced(broker) and ticket(broker)["status"] == "submitted" and venues.PENDING not in snapshot(broker)


# ----------------------------------------------------------------------- Webull: a partial fill meets a new size

def test_webull_refuses_a_new_size_after_a_fill_that_came_first(broker):
    place(broker)
    broker.before["orders/replace"] = lambda: broker.fill("order-one", 4, 100)
    with pytest.raises(ValueError, match='The order was not changed. It says: "The quantity of a partially filled order cannot'):
        modify(broker, quantity=8)
    assert (ticket(broker)["qty"], ticket(broker)["price"], ticket(broker)["status"]) == (10, "100", "partially_filled")
    assert (shown(broker)["qty"], shown(broker)["filled_qty"], snapshot(broker)["position_details"][0]["shares"]) == ("10", "4", 4)
    assert venues.PENDING not in snapshot(broker)
    modify(broker, limit_price="101")       # its price can still change


def outgrow(broker):
    """4 of 10 fill first, and Webull takes the new size as the units still to come."""
    broker.resize = "remaining"
    place(broker)
    broker.before["orders/replace"] = lambda: broker.fill("order-one", 4, 100)


@pytest.mark.parametrize("quantity, total", [(8, 12), (15, 19)])
def test_an_order_larger_than_asked_for_is_cancelled_at_once(broker, quantity, total):
    outgrow(broker)
    answer = client(broker.db).post("/api/paper/webull/orders/order-one/modify", json=dict(book="live", quantity=quantity))
    assert (answer.status_code, answer.json()["detail"]) == (
        409, f"Part of this order filled during the change, and Webull reports a size of {total} instead of {quantity}. "
             "The order is cancelled. Check what it filled.")
    assert len(broker.paths("orders/cancel")) == 1 and broker.orders["order-one"]["status"] == "CANCELLED"
    assert (ticket(broker)["status"], ticket(broker)["qty"], shown(broker)["filled_qty"]) == ("cancelled", 10, "4")
    assert venues.PENDING not in snapshot(broker)
    venues.refresh(broker.db, "live")
    assert ticket(broker)["qty"] == 10, "a size nobody asked for is never the ticket's"


def test_a_failed_cancel_of_a_larger_order_is_repeated_until_it_ends(broker):
    outgrow(broker)
    lose(broker, "orders/cancel")
    with pytest.raises(ValueError, match="a size of 12 instead of 8. Webull did not confirm the cancel of the rest. It is tried again shortly"):
        modify(broker, quantity=8)
    venues.refresh(broker.db, "live")
    assert (ticket(broker)["status"], ticket(broker)["qty"], broker.orders["order-one"]["status"]) == ("unconfirmed", 10, "PARTIAL_FILLED")
    page = dict(id="live", position_details=[])
    with paper.transaction(broker.db) as c:
        venues.decorate(c, page)
    row, = page["tickets"]
    assert (row["status"], row["warning"]) == ("unconfirmed", "Larger than the 8 you asked for. The rest is being cancelled.")
    with pytest.raises(ValueError, match="has not reported your last change"):
        modify(broker, limit_price="1")
    venues.poll(broker.db)
    assert broker.orders["order-one"]["status"] == "CANCELLED"
    venues.poll(broker.db)
    assert (ticket(broker)["status"], ticket(broker)["qty"]) == ("cancelled", 10) and venues.PENDING not in snapshot(broker)
    assert len(broker.paths("orders/cancel")) == 2


def test_a_larger_order_that_fills_before_the_cancel_is_told(broker):
    outgrow(broker)
    broker.before["orders/cancel"] = lambda: broker.fill("order-one", 8, 100)
    with pytest.raises(ValueError, match="a size of 12 instead of 8. The order is filled. Check what it filled."):
        modify(broker, quantity=8)
    assert (ticket(broker)["status"], ticket(broker)["qty"], shown(broker)["filled_qty"]) == ("filled", 10, "12")


def test_a_larger_order_found_by_a_later_poll_is_cancelled(broker):
    """The answer and the report after it were both lost."""
    outgrow(broker)
    broker.after["orders/replace"] = webull.WebullError("unavailable")
    broker.before["orders/replace"] = lambda: (broker.fill("order-one", 4, 100), broker.fail.update(
        {"orders/get": [webull.WebullError("unavailable")] * 2, "accounts/list": [webull.WebullError("unavailable")] * 2}))
    with pytest.raises(ValueError, match="may still take effect"):
        modify(broker, quantity=8)
    assert ticket(broker)["status"] == "unconfirmed" and not broker.paths("orders/cancel")
    broker.fail.clear()
    venues.poll(broker.db)
    assert broker.orders["order-one"]["status"] == "CANCELLED"


def test_a_fill_that_webull_counts_in_the_new_size_is_fine(broker):
    """A poll in the middle still sees 4 of 10. That is the size from before the change, not a larger order."""
    place(broker)
    broker.resize = "total"
    broker.before["orders/replace"] = lambda: (broker.fill("order-one", 4, 100), venues.poll(broker.db))
    assert modify(broker, quantity=8)["message"] == "Webull reports the new terms."
    assert (ticket(broker)["qty"], ticket(broker)["status"]) == (8, "partially_filled") and not broker.paths("orders/cancel")


def test_a_report_that_is_late_is_not_a_larger_order(broker):
    """Neither the old size without a fill, nor a report from before the change with a size from even earlier."""
    place(broker, qty=20)
    late = venues.download(KEY)
    modify(broker, quantity=10)
    grow(broker, "order-one", 8)
    with paper.transaction(broker.db) as c:
        venues.save(c, "live", late)
    venues.poll(broker.db)
    assert ticket(broker)["status"] == "unconfirmed" and not broker.paths("orders/cancel")
    assert "outgrown" not in snapshot(broker)[venues.PENDING]["order-one"]
    broker.orders["order-one"]["total_quantity"] = "8"
    venues.poll(broker.db)
    assert (ticket(broker)["status"], ticket(broker)["qty"]) == ("submitted", 8)


@pytest.mark.parametrize("total, filled, status, qty", [
    ("10", None, "uncertain", 10), (None, None, "uncertain", 10), ("15", None, "filled", 15), ("10", "10", "filled", 10), ("15", "15", "filled", 15)])
def test_filled_without_a_quantity_never_settles_a_new_size(broker, total, filled, status, qty):
    """FILLED alone does not say which size: 10 before the change or 15 after it."""
    place(broker)
    grow(broker, "order-one", 15)
    broker.orders["order-one"].update(status="FILLED", total_quantity=total, filled_quantity=filled, filled_price="100")
    for _ in range(2):
        venues.refresh(broker.db, "live")
        assert (ticket(broker)["status"], ticket(broker)["qty"]) == (status, qty)
        assert (venues.PENDING in snapshot(broker)) == (status == "uncertain")
    if status == "uncertain":
        with paper.transaction(broker.db) as c:
            assert venues.unresolved_ticket(c, "live", "AAPL")
        broker.orders["order-one"].update(total_quantity="15", filled_quantity="15")
        venues.refresh(broker.db, "live")
        assert (ticket(broker)["status"], ticket(broker)["qty"]) == ("filled", 15) and venues.PENDING not in snapshot(broker)


@pytest.mark.parametrize("total", ["10", None])
def test_filled_without_a_quantity_still_settles_a_new_price(broker, total):
    place(broker)
    lose(broker)
    with pytest.raises(ValueError, match="stays unconfirmed"):
        modify(broker, limit_price="101")
    broker.orders["order-one"].update(status="FILLED", total_quantity=total, filled_quantity=None, filled_price="100")
    venues.refresh(broker.db, "live")
    assert ticket(broker)["status"] == "filled" and venues.PENDING not in snapshot(broker)


def test_a_price_change_that_meets_a_fill_names_no_size(broker):
    broker.resize = "remaining"
    place(broker)
    broker.before["orders/replace"] = lambda: broker.fill("order-one", 4, 100)
    assert modify(broker, limit_price="101", quantity=10)["message"] == "Webull reports the new terms."
    assert (ticket(broker)["qty"], ticket(broker)["price"], ticket(broker)["status"]) == (10, "101", "partially_filled")


@pytest.mark.parametrize("answer", [{}, None, [], "ok", {"client_order_id": "another"}])
def test_an_unclear_answer_to_a_change_proves_nothing(broker, monkeypatch, answer):
    place(broker)
    monkeypatch.setattr(venues, "sandbox", lambda path, params, body=None: answer if path == "orders/replace" else broker(path, params, body))
    with pytest.raises(ValueError, match="may still take effect"):
        modify(broker, limit_price="99")
    assert ticket(broker)["status"] == "unconfirmed"


@pytest.mark.parametrize("error, words", [(webull.WebullError("invalid", 417), "refused"), (webull.WebullError("limited", 429), "request limit"),
                                          (webull.WebullError("unavailable"), "could not be read first, so nothing was sent")])
def test_without_the_current_terms_nothing_is_sent(broker, error, words):
    place(broker)
    broker.fail["orders/get"] = [error]
    with pytest.raises(ValueError, match=words):
        modify(broker, limit_price="99")
    assert not replaced(broker) and ticket(broker)["status"] == "submitted"


@pytest.mark.parametrize("report", [None, {}, [], {"client_order_id": "order-one"}, {"client_order_id": "other", "orders": [{}]},
                                    {"client_order_id": "order-one", "orders": [{}]}])
def test_an_unreadable_report_stops_the_change(broker, monkeypatch, report):
    place(broker)
    monkeypatch.setattr(venues, "sandbox", lambda path, params, body=None: report if path == "orders/get" else broker(path, params, body))
    with pytest.raises(ValueError, match="did not clearly report this order"):
        modify(broker, limit_price="99")
    assert not replaced(broker)


@pytest.mark.parametrize("own, why", [
    (dict(status="FILLED", filled_quantity="10"), "already filled"), (dict(status="CANCELLED"), "already cancelled"),
    (dict(status="CANCELLED", filled_quantity=None), "has not confirmed"), (dict(total_quantity=None), "size of this order"),
    (dict(symbol="MSFT"), "did not clearly report"), (dict(order_type="TRAILING_STOP_LOSS"), "cannot be modified here"),
    (dict(combo_type="OTOCO"), "part of a bracket"), (dict(side=None), "side of this order")])
def test_the_order_as_webull_reports_it_now_decides(broker, own, why):
    """The saved list still calls it working. The report read just before the change says otherwise."""
    place(broker)
    broker.orders["order-one"].update(own)
    with pytest.raises(ValueError, match=why):
        modify(broker, limit_price="99")
    assert not replaced(broker)


# ------------------------------------------------------------------------------------ Webull: which orders, whose

@pytest.mark.parametrize("status", ["filled", "cancelled", "canceled", "rejected", "expired", "failed"])
def test_a_finished_order_is_refused_without_a_request(broker, status):
    place(broker)
    query(broker.db, "UPDATE tickets SET status=?", status)
    for act in (lambda: modify(broker, limit_price="99"), lambda: cancel(broker)):
        with pytest.raises(ValueError, match=f"already {status}"):
            act()
    assert not broker.calls


@pytest.mark.parametrize("status", ["preparing", "unconfirmed", "uncertain"])
def test_an_order_in_doubt_is_refused_without_a_request(broker, status):
    place(broker)
    query(broker.db, "UPDATE tickets SET status=?", status)
    for act in (lambda: modify(broker, limit_price="99"), lambda: cancel(broker, allow_automated=True)):
        with pytest.raises(ValueError, match="has not confirmed the state"):
            act()
    assert not broker.calls


def test_an_order_that_is_still_being_sent_is_refused(broker, monkeypatch):
    place(broker)
    monkeypatch.setattr(venues, "_placing", {"order-one"})
    with pytest.raises(ValueError, match="has not confirmed the state"):
        cancel(broker)


def test_an_unknown_order_or_an_unlinked_book_is_refused(broker):
    place(broker)
    for ref in ("another", "order-on"):
        with pytest.raises(ValueError, match="Choose a Webull paper order"):
            cancel(broker, ref)
    other_token(broker.db)
    theirs, = [row["id"] for row in query(broker.db, "SELECT id FROM paper_portfolios WHERE id<>'live'")]
    with pytest.raises(ValueError, match="not linked to a Webull paper account"):
        venues.cancel_manual_order(broker.db, theirs, "order-one")
    assert not broker.calls


def test_another_account_behind_the_same_link_is_refused(broker):
    place(broker)
    query(broker.db, "UPDATE sandbox_book SET fingerprint='other'")
    for act in (lambda: modify(broker, limit_price="99"), lambda: cancel(broker)):
        with pytest.raises(ValueError, match="could not be confirmed. Nothing was sent."):
            act()
    assert {path for path, _, _ in broker.calls} == {"accounts/list"}


def test_a_new_ticket_can_be_cancelled_before_the_list_shows_it(broker):
    venues.submit(broker.db, "live", "AAPL", False, "BUY", 1, Decimal(100), "order-one")
    assert all(order["ref"] != "order-one" for order in snapshot(broker)["broker_orders"])
    assert cancel(broker)["message"] == "Webull reports the order as cancelled."


def test_an_order_without_a_ticket_is_found_in_the_list(broker):
    place(broker)
    query(broker.db, "DELETE FROM tickets")
    modify(broker, limit_price="99")
    cancel(broker)
    assert (shown(broker)["limit_price"], shown(broker)["status"]) == ("99", "cancelled")


def test_a_bracket_is_left_to_webull(broker):
    place(broker)
    data = snapshot(broker)
    data["broker_orders"] *= 2
    query(broker.db, "UPDATE sandbox_book SET snapshot=?", json.dumps(data))
    with pytest.raises(ValueError, match="part of a bracket"):
        cancel(broker)


@pytest.mark.parametrize("protective", [False, True])
def test_an_automated_order_needs_a_clear_yes(broker, protective):
    """An automated entry has a job. A protective sell has only its position."""
    place(broker)
    if protective:
        exiting(broker.db, exit_ref="order-one")
    else:
        job(broker.db)
        query(broker.db, "UPDATE tickets SET job='job'")
    http = client(broker.db)
    refused = http.post("/api/paper/webull/orders/order-one/modify", json=dict(book="live", limit_price="99"))
    assert (refused.status_code, refused.json()["detail"]) == (409, "Stop or pause automation before modifying an automated order.")
    for body in (dict(book="live"), dict(book="live", allow_automated=False)):
        refused = http.post("/api/paper/webull/orders/order-one/cancel", json=body)
        assert refused.status_code == 409 and "Confirm that you want to cancel an automated order" in refused.json()["detail"]
    assert not broker.calls
    with paper.transaction(broker.db) as c:
        page = dict(id="live", position_details=[])
        venues.decorate(c, page)
    assert [(order["ref"], order["automated"]) for order in page["tickets"]] == [("order-one", True)]
    assert http.post("/api/paper/webull/orders/order-one/cancel", json=dict(book="live", allow_automated=True)).status_code == 200
    assert broker.orders["order-one"]["status"] == "CANCELLED"


def test_no_database_transaction_or_unlocked_symbol_during_a_request(broker, monkeypatch):
    place(broker)
    seen = []

    def watched(path, params, body=None):
        with paper.transaction(broker.db):      # a writer would wait here for a transaction left open
            pass
        if path in ("orders/replace", "orders/cancel"):
            with ThreadPoolExecutor(1) as pool:
                free = pool.submit(venues.symbol_order_lock("live", "AAPL", False).acquire, blocking=False).result()
            seen.append((path, free, webull._priority.get()))
        return broker(path, params, body)
    monkeypatch.setattr(venues, "sandbox", watched)
    modify(broker, limit_price="99")
    cancel(broker)
    assert seen == [("orders/replace", False, webull.ORDER), ("orders/cancel", False, webull.ORDER)]


def test_changes_at_once_never_overlap(broker):
    """One waits for the other's report or is told to. The order always ends with the terms of a change that was sent."""
    place(broker)

    def act(price):
        try:
            return modify(broker, limit_price=price)["status"]
        except ValueError as error:
            return str(error)
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(act, ("96", "97", "98", "99")))
    assert "replace_requested" in answers
    assert all(answer == "replace_requested" or "has not reported your last change" in answer for answer in answers)
    assert len(replaced(broker)) == answers.count("replace_requested")
    assert ticket(broker)["price"] == broker.orders["order-one"]["limit_price"] == replaced(broker)[-1]["limit_price"]


# ------------------------------------------------------------------------------------------ Webull: long order lists

def test_a_change_and_a_cancel_are_reconciled_across_pages(broker):
    refs = [f"order-{index:02}" for index in range(7)]
    for index, ref in enumerate(refs):
        place(broker, ref, code=f"T{chr(65 + index)}", qty=1, limit="10")
    broker.page_size = 2
    broker.fill(refs[0], 1, 10)
    modify(broker, refs[5], limit_price="11")
    for ref in refs[1:4]:
        cancel(broker, ref)
    assert {ref: ticket(broker, ref)["status"] for ref in refs} == dict(zip(refs, ["filled"] + ["cancelled"] * 3 + ["submitted"] * 3))
    data = snapshot(broker)
    assert (len(data["broker_orders"]), data["open_orders"], shown(broker, refs[5])["limit_price"]) == (7, 3, "11")
    pages = [params.get("pagination_key") for _, params, _ in broker.paths("orders/open-orders/list")][-2:]
    history = [params.get("pagination_key") for _, params, _ in broker.paths("orders/historical-orders/list")][-2:]
    assert pages == history == [None, "2"]


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_missing_page_of_open_orders(broker, monkeypatch, when):
    """Before a change it hides other orders, so nothing is sent. After it, the last whole list stays."""
    for ref, code in (("order-one", "AAPL"), ("order-two", "MSFT"), ("order-three", "TSLA")):
        place(broker, ref, code=code, qty=1)
    broker.page_size, before = 2, snapshot(broker)

    def broken(path, params, body=None):
        if path == "orders/open-orders/list" and "pagination_key" in params and (when == "before" or replaced(broker)):
            raise webull.WebullError("unavailable", 500)
        return broker(path, params, body)
    monkeypatch.setattr(venues, "sandbox", broken)
    if when == "before":
        with pytest.raises(ValueError, match="account could not be read first, so nothing was sent"):
            modify(broker, limit_price="99")
        assert not replaced(broker) and ticket(broker)["price"] == "100"
        return
    assert modify(broker, limit_price="99")["message"] == "Webull reports the new terms."
    assert ticket(broker)["price"] == "99", "the order itself was read"
    assert snapshot(broker)["synced"] > before["synced"] and shown(broker)["limit_price"] == "100"


# --------------------------------------------------------------------------------------------- Webull: the routes

@pytest.mark.parametrize("path, own", [
    ("cancel", dict(book="lv_0123456789abcdef")), ("cancel", dict(allow_automated="yes")), ("cancel", dict(ref="x")), ("cancel", dict(book=5)),
    ("modify", dict(book="lv_0123456789abcdef")), ("modify", dict(quantity=1.5)), ("modify", dict(quantity="2")), ("modify", dict(quantity=0)),
    ("modify", dict(hours="overnight")), ("modify", dict(order_type="TRAILING_STOP_LOSS")), ("modify", dict(order_type=5)),
    ("modify", dict(limit_price=-1)), ("modify", dict(stop_price="Infinity")), ("modify", dict(time_in_force="IOC")),
    ("modify", dict(support_trading_session="ALL"))])
def test_the_webull_routes_check_their_body(broker, path, own):
    place(broker)
    assert client(broker.db).post(f"/api/paper/webull/orders/order-one/{path}", json=dict(dict(book="live"), **own)).status_code == 422
    assert not broker.calls


@pytest.mark.parametrize("kind, sent", [("market", "MARKET"), ("limit", "LIMIT"), ("stop", "STOP_LOSS"), ("stop_limit", "STOP_LOSS_LIMIT")])
@pytest.mark.parametrize("tif", ["day", "DAY"])
def test_the_pages_words_and_webulls_words_mean_the_same(broker, kind, sent, tif):
    for word in (kind, sent):
        code = "AAPL" if word == kind else "MSFT"
        broker.shares[code] = (10, 100)
        ref = place(broker, f"order-{word}", code=code, side="SELL")
        body = dict(book="live", order_type=word, time_in_force=tif, limit_price="101" if "limit" in kind else None,
                    stop_price="101" if "stop" in kind else None)
        answer = client(broker.db).post(f"/api/paper/webull/orders/{ref}/modify", json=body)
        assert answer.status_code == 200, answer.text
        item, = replaced(broker)
        assert (item["order_type"], item["time_in_force"]) == (sent, "DAY")


@pytest.mark.parametrize("ref", ["a" * 65, "a.b", "a|b", "a%20b", "é"])
def test_a_ref_has_one_shape(broker, ref):
    for path, own in (("cancel", {}), ("modify", dict(limit_price="1"))):
        assert client(broker.db).post(f"/api/paper/webull/orders/{ref}/{path}", json=dict(book="live", **own)).status_code == 422


def test_a_protected_portfolio_needs_its_owner(broker):
    place(broker)
    local = "/api/paper/orders/1/modify"
    webulls = "/api/paper/webull/orders/order-one/"
    calls = ((local, dict(quantity=1)), (webulls + "modify", dict(limit_price="99")), (webulls + "cancel", {}))
    owner, other = owner_token(broker.db), other_token(broker.db)
    for token, status in ((None, 401), ("forged", 401), (other, 403)):
        for path, own in calls:
            assert client(broker.db, token).post(path, json=dict(book="live", **own)).status_code == status, (path, status)
    assert not broker.calls and ticket(broker)["status"] == "submitted"
    assert client(broker.db, owner).post(webulls + "cancel", json=dict(book="live")).status_code == 200


def test_another_web_page_cannot_change_an_order(broker):
    place(broker)
    for path, own in (("cancel", {}), ("modify", dict(limit_price="99"))):
        answer = client(broker.db).post(f"/api/paper/webull/orders/order-one/{path}", json=dict(book="live", **own),
                                        headers={"Origin": "https://example.test"})
        assert answer.status_code == 403
    assert not broker.calls


def test_answers_carry_no_account_or_secret(broker, monkeypatch):
    monkeypatch.setenv("WEBULL_PAPER_API_SECRET", "paper-secret-fixture")
    place(broker)
    http, path = client(broker.db), "/api/paper/webull/orders/order-one/"
    said = f"account {KEY} key paper-secret-fixture owner@example.test"
    answers = []
    for call, body in (("modify", dict(book="live", limit_price="99")), ("cancel", dict(book="live"))):
        broker.fail["orders/replace" if call == "modify" else "orders/cancel"] = [refusal(said)]
        answers.append(http.post(path + call, json=body))
    broker.before["orders/cancel"] = lambda: (_ for _ in ()).throw(RuntimeError(said))
    answers.append(http.post(path + "cancel", json=dict(book="live")))
    assert [answer.status_code for answer in answers] == [409, 409, 503]
    answers += [http.post(path + "modify", json=dict(book="live", limit_price="98")), http.post(path + "cancel", json=dict(book="live"))]
    for answer in answers:
        assert not any(secret in answer.text for secret in (KEY, "paper-secret-fixture", "owner@example.test", venues.sha256(KEY.encode()).hexdigest()))


def test_the_order_list_names_what_the_buttons_need_and_a_model_never_sees_the_ref(broker):
    ref = place(broker, uuid4().hex)
    with paper.transaction(broker.db) as c:
        page = dict(id="live", position_details=[])
        venues.decorate(c, page)
    row, = page["tickets"]
    assert {name: row[name] for name in ("ref", "order_type", "limit_price", "time_in_force", "automated")} == dict(
        ref=ref, order_type="limit", limit_price="100", time_in_force="DAY", automated=False)
    assert ref not in redaction.redact(json.dumps(page["tickets"]))


@pytest.mark.parametrize("path, act", [("/trading/orders/replace", lambda broker: modify(broker, limit_price="99")),
                                       ("/trading/orders/cancel", lambda broker: cancel(broker))])
def test_the_request_goes_to_the_paper_host_and_a_timeout_stays_open(broker, monkeypatch, path, act):
    """The real request code over a mocked transport: host, path, body and what a lost answer means."""
    place(broker)
    sent = []

    def respond(request):
        sent.append((request.url.host, request.url.path, json.loads(request.content)))
        raise webull.httpx.ReadTimeout("lost", request=request)

    async def lane(self):
        return webull.httpx.AsyncClient(transport=webull.httpx.MockTransport(respond))
    monkeypatch.setattr(webull, "setting", lambda name: "fixture" if "TOKEN" not in name else None)
    monkeypatch.setattr(type(webull._lane(path)), "client", lane)
    monkeypatch.setattr(venues, "sandbox", lambda name, params, body=None: webull._market_request("/trading/" + name, params, body, paper=True)
                        if "/trading/" + name == path else broker(name, params, body))
    with pytest.raises(ValueError, match="did not answer the request. The c.* may still take effect"):
        act(broker)
    (host, asked, body), = sent
    assert (host, asked, body["account_id"]) == (webull.PAPER_HOST, path, KEY)
    assert ticket(broker)["price"] == "100"


def test_real_app_mounts_local_paper_order_modify(desk, monkeypatch):
    from backend import main
    order = desk.order(price="100")
    monkeypatch.setattr(main.app.state, "feed", SimpleNamespace(db_path=desk.db), raising=False)
    http = TestClient(main.app, base_url="http://127.0.0.1:8001")
    answer = http.post(f"/api/paper/orders/{order['id']}/modify", json=dict(book="live", trigger_price="101.25"))
    assert answer.status_code == 200, answer.text
    assert answer.json()["trigger_price"] == "101.25"


def test_real_app_mounts_webull_order_routes_and_assistant_strips_ref(broker, monkeypatch):
    from backend import assistant_data, main
    ref = place(broker, uuid4().hex)
    monkeypatch.setattr(main.app.state, "feed", SimpleNamespace(db_path=broker.db), raising=False)
    http = TestClient(main.app, base_url="http://127.0.0.1:8001")
    profile = query(broker.db, "SELECT profile_id FROM paper_portfolios WHERE id='live'")[0]["profile_id"]
    assistant_view = assistant_data.portfolios(broker.db, profile, "live", "")
    assert assistant_view["option_or_sandbox_orders"]
    assert all("ref" not in row for row in assistant_view["option_or_sandbox_orders"])
    assert ref not in json.dumps(assistant_view)

    mod = http.post(f"/api/paper/webull/orders/{ref}/modify", json=dict(book="live", limit_price="99.50"))
    assert mod.status_code == 200, mod.text
    can = http.post(f"/api/paper/webull/orders/{ref}/cancel", json=dict(book="live"))
    assert can.status_code == 200, can.text
