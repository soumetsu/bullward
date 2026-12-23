"""Prompt 87 AC2-7: the Replay soak's independent fill oracle applies the order's trigger before picking a print."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from backend import paper
from backend.observations import initialize_database, record_observation
from backend.replay_soak import InvariantChecker


def test_a_limit_fills_on_the_first_print_that_meets_it(tmp_path):
    db = tmp_path / "soak.sqlite3"
    initialize_database(db)
    submitted = datetime(2026, 12, 22, 14, 31, tzinfo=UTC)
    ids = []
    for offset, price in ((5, 101), (10, 99), (15, 98)):
        moment = submitted + timedelta(seconds=offset)
        ids.append(record_observation(db, {"id": "SPY", "time": int(moment.timestamp() * 1000), "price": price},
                                      moment))
    order = {"symbol": "SPY", "after_id": 0, "submitted_at": paper.stamp(submitted), "side": "buy",
             "order_type": "limit", "trigger_price": "100"}
    checker = InvariantChecker(db)
    assert checker._next_print(order) == (ids[1], Decimal("99"))       # 101 does not meet a 100 buy limit
    assert checker._next_print(dict(order, side="sell", trigger_price="100.5")) == (ids[0], Decimal("101"))
    assert checker._next_print(dict(order, trigger_price="90")) is None  # never met
