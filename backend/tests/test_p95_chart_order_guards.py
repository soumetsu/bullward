"""Prompt 95 review: the chart's paper order changes refuse a stale view, and the chart's Close never sells shares that
automation manages. Local paper simulator only; no network."""
from contextlib import closing
from datetime import timedelta
import sqlite3
from unittest.mock import patch

import pytest

from backend import database, paper
from backend.paper_order_routes import ExpectedOrder
from backend.tests.test_order_hours import NOON
from backend.tests.test_p94_order_management import desk, exiting, hold, job, query  # noqa: F401  (desk is a fixture)


def expected(order, **own):
    return {"quantity": order["quantity"], "order_type": order["order_type"], "trigger_price": order["trigger_price"],
            "hours": order["hours"], **own}


def test_a_move_applies_only_to_the_order_the_user_confirmed(desk):
    order = desk.order(price="100")
    with pytest.raises(ValueError, match="changed since you reviewed it"):
        paper.modify_manual(desk.db, "live", order["id"], trigger_price="101", expected=expected(order, order_type="stop"))
    with pytest.raises(ValueError, match="changed since you reviewed it"):
        paper.modify_manual(desk.db, "live", order["id"], trigger_price="101", expected=expected(order, trigger_price="99.99"))
    assert query(desk.db, "SELECT trigger_price FROM paper_orders")[0]["trigger_price"] == "100"
    moved = paper.modify_manual(desk.db, "live", order["id"], trigger_price="101", expected=expected(order, trigger_price="100.00"))
    assert moved["trigger_price"] == "101"
    assert paper.modify_manual(desk.db, "live", order["id"], quantity=2)["quantity"] == 2, "without expected it works as before"


def test_a_cancel_applies_only_to_the_order_the_user_confirmed(desk):
    order = desk.order(price="100")
    with pytest.raises(ValueError, match="changed since you reviewed it"):
        paper.cancel_manual(desk.db, "live", order["id"], expected(order, quantity=3))
    assert query(desk.db, "SELECT status FROM paper_orders")[0]["status"] == "pending"
    assert paper.cancel_manual(desk.db, "live", order["id"], expected(order))["status"] == "cancelled"


def test_a_chart_close_never_sells_shares_automation_manages(desk):
    hold(desk.db, 8)
    exiting(desk.db)                                   # automation holds 5 of the 8 AAPL shares (exiting still holds them)
    with paper.transaction(desk.db) as c:
        assert paper.managed_shares(c, "live", "AAPL") == 5
    refused = desk.order(action="sell", quantity=4, order_type="market", price=None, keep_automation=True)
    assert refused["status"] == "rejected"
    assert refused["reason"] == "Automation manages 5 of these shares; this sale may sell at most 3."
    allowed = desk.order(action="sell", quantity=3, order_type="market", price=None, keep_automation=True)
    assert allowed["status"] == "pending"
    plain = desk.order(action="sell", quantity=4, order_type="market", price=None)
    assert plain["status"] == "pending", "the regular ticket keeps its old rule"


def test_closed_automation_positions_do_not_count(desk):
    hold(desk.db, 8)
    exiting(desk.db)
    query(desk.db, "UPDATE automation_positions SET status='closed'")
    assert desk.order(action="sell", quantity=8, order_type="market", price=None, keep_automation=True)["status"] == "pending"


def test_a_chart_close_leaves_room_for_working_manual_sells_whichever_fills_first(desk):
    hold(desk.db, 8)
    exiting(desk.db)                                   # automation manages 5 of the 8
    assert desk.order(action="sell", quantity=2, order_type="market", price=None)["status"] == "pending"   # regular sell
    linked = desk.order(action="sell", quantity=2, order_type="limit", price="500")
    job(desk.db, order=linked["id"])                   # an automation order is not one of the user's working sells
    refused = desk.order(action="sell", quantity=3, order_type="market", price=None, keep_automation=True)
    assert refused["reason"] == ("Automation manages 5 of these shares and working sell orders cover 2; "
                                 "this sale may sell at most 1.")
    assert desk.order(action="sell", quantity=1, order_type="market", price=None, keep_automation=True)["status"] == "pending"
    assert paper.paper_state(desk.db, "live", "AAPL")["ownership"] == {
        "symbol": "AAPL", "shares": 8, "managed": 5, "working_sells": 3, "own": 0}
    desk.trade(100, NOON + timedelta(minutes=1))       # both manual sells fill on the same receipt
    assert query(desk.db, "SELECT shares FROM paper_accounts WHERE id='live'")[0]["shares"] == 5, "automation keeps its 5"


def test_a_pending_position_counts_once_its_entry_has_filled(desk):
    hold(desk.db, 8)
    entry = desk.order(quantity=5, order_type="limit", price="1")
    exiting(desk.db)
    query(desk.db, "UPDATE automation_positions SET status='pending', entry_order=?", entry["id"])
    with paper.transaction(desk.db) as c:
        assert paper.managed_shares(c, "live", "AAPL") == 0, "an entry that has not filled holds no shares"
    query(desk.db, "UPDATE paper_orders SET status='filled' WHERE id=?", entry["id"])
    with paper.transaction(desk.db) as c:
        assert paper.managed_shares(c, "live", "AAPL") == 5


def test_expected_accepts_any_stored_order_size():
    assert ExpectedOrder(quantity=1_000_001, order_type="limit", trigger_price="1500000000").quantity == 1_000_001


def test_an_accepted_close_is_checked_again_when_it_fills(desk):
    hold(desk.db, 8)
    exiting(desk.db)                                   # automation manages 5; the user owns 3
    regular = desk.order(action="sell", quantity=1, order_type="limit", price="1")
    close = desk.order(action="sell", quantity=2, order_type="market", price=None, keep_automation=True)
    assert close["status"] == "pending" and close["keep_automation"] == 1 and regular["keep_automation"] == 0
    paper.modify_manual(desk.db, "live", regular["id"], quantity=2)   # the regular sale now takes 2 of the 3
    desk.trade(100, NOON + timedelta(minutes=1))
    orders = {row["id"]: row for row in query(desk.db, "SELECT id, status, reason FROM paper_orders")}
    assert orders[regular["id"]]["status"] == "filled"
    assert orders[close["id"]]["status"] == "rejected"
    assert orders[close["id"]]["reason"] == ("Automation manages 5 of the 6 shares now held, so this Close of 2 was not "
                                             "filled and the run keeps its shares.")
    assert query(desk.db, "SELECT shares FROM paper_accounts WHERE id='live'")[0]["shares"] == 6


def test_a_retry_must_keep_the_close_protection(desk):
    hold(desk.db, 8)
    desk.order(action="sell", quantity=1, order_type="market", price=None, keep_automation=True, key="close-1")
    with pytest.raises(ValueError, match="belongs to a different order"):
        desk.order(action="sell", quantity=1, order_type="market", price=None, key="close-1")
    again = desk.order(action="sell", quantity=1, order_type="market", price=None, keep_automation=True, key="close-1")
    assert again["keep_automation"] == 1 and len(query(desk.db, "SELECT id FROM paper_orders")) == 1


def test_v20_adds_the_close_protection_to_existing_orders(tmp_path):
    path = tmp_path / "v19.sqlite3"
    with patch.object(database, "SCHEMA_VERSION", 19):
        database.migrate_database(path)
    with closing(sqlite3.connect(path)) as connection:
        assert "keep_automation" not in {row[1] for row in connection.execute("PRAGMA table_info(paper_orders)")}
    database.migrate_database(path)
    with closing(sqlite3.connect(path)) as connection:
        columns = {row[1]: row for row in connection.execute("PRAGMA table_info(paper_orders)")}
        assert columns["keep_automation"][4] == "0" and connection.execute("PRAGMA user_version").fetchone()[0] == database.SCHEMA_VERSION


def test_a_filled_automation_exit_stops_counting_before_it_settles(desk):
    hold(desk.db, 8)
    exiting(desk.db)                                   # automation manages 5 and is selling them
    exit_order = desk.order(action="sell", quantity=5, order_type="limit", price="1")
    query(desk.db, "UPDATE automation_positions SET exit_order=?", exit_order["id"])
    close = desk.order(action="sell", quantity=3, order_type="market", price=None, keep_automation=True)
    assert close["status"] == "pending", "the exit is automation's, not one of the user's working sells"
    desk.trade(100, NOON + timedelta(minutes=1))       # the exit and the Close fill on the same receipt, exit first
    statuses = {row["id"]: row["status"] for row in query(desk.db, "SELECT id, status FROM paper_orders")}
    assert statuses[exit_order["id"]] == "filled" and statuses[close["id"]] == "filled"
    assert query(desk.db, "SELECT shares FROM paper_accounts WHERE id='live'")[0]["shares"] == 0
    with paper.transaction(desk.db) as c:
        assert paper.managed_shares(c, "live", "AAPL") == 0, "the filled exit is netted until settlement"


def test_only_a_sale_can_keep_automation_shares(desk):
    with pytest.raises(ValueError, match="Only a sale"):
        desk.order(action="buy", quantity=1, order_type="market", price=None, keep_automation=True)


def test_the_ownership_reads_stay_on_the_active_position_index(desk):
    with paper.transaction(desk.db) as c:
        plan = " ".join(row[3] for row in c.execute("EXPLAIN QUERY PLAN " + paper.MANAGED_SHARES, ("live", "AAPL")))
    assert "automation_positions_book_symbol_exposure" in plan and "automation_positions_book_closed" not in plan, plan
