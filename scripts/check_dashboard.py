"""Offline checks for the dashboard and immediate manual paper fills."""

from datetime import datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from unittest.mock import patch

from backend.live_feed import SYMBOL
from backend.market_bars import store_bars
from backend.observations import SOURCE_LABELS, initialize_database, record_observation
from backend.overview import coverage, market_session
from backend.paper import execute_action, fill_paused_order, paper_state
from backend.workspace import workspace


def check(db):
    initialize_database(db)
    at = datetime.fromisoformat
    for stamp, expected in [
        ("2026-11-26T15:00Z", "closed"), ("2026-11-27T17:59Z", "RTH"),
        ("2026-11-27T18:00Z", "ATH"), ("2026-11-30T02:00Z", "OVN"),
        ("2026-11-30T12:00Z", "PRE"), ("2027-01-04T15:00Z", "RTH"),
    ]:
        assert market_session(at(stamp)) == expected
    assert workspace(db)["market"]["price"] is None
    for minute, price in [("2026-11-23T20:59:00Z", 90), ("2026-11-24T14:30:00Z", 100)]:
        store_bars(db, SYMBOL, [dict(time=minute, open=price, high=price, low=price, close=price)],
                   "fixture", "RTH")
    market = workspace(db)["market"]
    assert (market["price"], market["previous"]) == (100, 90)
    assert coverage(db, SYMBOL)["saved_minutes"] == {"RTH": 2}

    def receipt(price, second, source):
        when = at(f"2026-11-24T14:32:{second:02}Z")
        return record_observation(db, dict(id=SYMBOL, price=price, time=int(when.timestamp()*1000)),
                                  when, source=source)

    first = receipt(101, 0, "other_feed")
    later = receipt(200, 1, "other_feed")
    book = str(uuid4())
    def order(action, qty, key, quote, account=book, cursor=first):
        return execute_action(db, account, SYMBOL, action, key, qty, cursor, quote)

    assert order("buy", 2, "buy", first)["status"] == "filled"
    assert order("buy", 2, "buy", first)["status"] == "filled"
    assert order("buy", 100, "expensive", first)["status"] == "rejected"
    try:
        order("buy", 1, "future", later)
    except ValueError:
        pass
    else:
        raise AssertionError("Accepted a later replay price")
    pending = order("close", None, "close", None)
    assert pending["status"] == "pending"
    for _ in range(2):
        assert fill_paused_order(db, book, SYMBOL, pending["id"], first)["status"] == "filled"
    state = paper_state(db, book, SYMBOL)
    assert len(state["orders"]) == 3 and len(state["pnl"]) == 2
    assert state["account"]["cursor_id"] == first and Decimal(state["account"]["cash"]) == 1000
    assert state["orders"][0]["observation_id"] == first
    assert workspace(db)["market"]["price"] == 100
    old = receipt(102, 2, "webull")
    current = receipt(103, 3, "webull")
    try:
        order("buy", 1, "stale", old, "live", None)
    except ValueError:
        pass
    else:
        raise AssertionError("Accepted a superseded live trade")
    assert order("buy", 1, "live", current, "live", None)["status"] == "filled"
    assert workspace(db)["market"]["price"] == 103
    assert paper_state(db, "live", SYMBOL)["account"]["shares"] == 1
    print("PASS: schedule, saved marks, source isolation, paused and pending fills, retries, cash and stale quotes")


if __name__ == "__main__":
    # A second, test-only source proves receipts from different feeds stay separate.
    with TemporaryDirectory() as temp, patch.dict(SOURCE_LABELS, other_feed="Other feed (test)"):
        check(Path(temp) / "fixture.sqlite3")
