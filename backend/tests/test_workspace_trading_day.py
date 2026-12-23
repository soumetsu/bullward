"""Prompt 87 G8 (R1): the daily change uses the exchange calendar's trading date, not the reference ticker's last
print, so a stale SPY mark cannot anchor every portfolio to an old day."""

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest

from backend import workspace
from backend.live_feed import SYMBOL
from backend.observations import initialize_database, record_observation


class Clock(datetime):
    current = datetime(2026, 12, 21, 20, 0, tzinfo=UTC)

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


def observe(db, ticker, when, price):
    record_observation(db, {"id": ticker, "time": int(when.timestamp() * 1000), "price": price}, when)


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "trading-day.sqlite3"
    initialize_database(path)
    workspace.initialize_workspace(path)
    return path


def test_stale_reference_mark_does_not_turn_yesterdays_import_into_today(db):
    with patch("backend.lists.datetime", Clock), patch("backend.workspace.datetime", Clock):
        Clock.current = datetime(2026, 12, 21, 20, 0, tzinfo=UTC)          # Mon 15:00 ET: import at $100
        book = workspace.create_portfolio(db, workspace.DEFAULT_PROFILE_ID, workspace.PortfolioCreate(
            name="Imported", holdings_csv="Symbol,Quantity,Price,Cost Basis\nAAPL,1,100,90\n"))["id"]
        observe(db, "AAPL", datetime(2026, 12, 21, 20, 59, tzinfo=UTC), 110)    # Monday regular close
        if SYMBOL != "AAPL":
            observe(db, SYMBOL, datetime(2026, 12, 21, 20, 59, tzinfo=UTC), 500)  # reference feed then stalls
        observe(db, "AAPL", datetime(2026, 12, 22, 15, 0, tzinfo=UTC), 120)     # Tue 10:00 ET
        Clock.current = datetime(2026, 12, 22, 15, 30, tzinfo=UTC)
        summary = next(p for p in workspace.workspace(db)["portfolios"] if p["id"] == book)
    assert summary["since_import"] is False
    assert Decimal(summary["day_change"]) == Decimal("10")   # 120 against Monday's 110 close, not 120 - 100


@pytest.mark.parametrize("now, expected", [
    (datetime(2026, 12, 22, 15, 30, tzinfo=UTC), "2026-12-22"),   # Tuesday regular session
    (datetime(2026, 12, 26, 16, 0, tzinfo=UTC), "2026-12-24"),    # Saturday → the latest session (Christmas Eve)
    (datetime(2026, 12, 25, 16, 0, tzinfo=UTC), "2026-12-24"),    # Christmas holiday → previous session
])
def test_trading_day_comes_from_the_exchange_calendar(now, expected):
    start = workspace._trading_day_start(now).astimezone(workspace.EASTERN)
    assert (start.date().isoformat(), start.hour, start.minute) == (expected, 0, 0)


def test_an_import_after_the_overnight_roll_counts_as_since_import_before_and_after_midnight(db):
    """AC-11: Monday 20:05 ET belongs to Tuesday's trading date, for the label and for the ledger cutoff."""
    with patch("backend.lists.datetime", Clock), patch("backend.workspace.datetime", Clock):
        observe(db, "AAPL", datetime(2026, 12, 21, 20, 59, tzinfo=UTC), 95)     # Monday regular close
        Clock.current = datetime(2026, 12, 22, 1, 5, tzinfo=UTC)                # Mon 20:05 ET, overnight session
        book = workspace.create_portfolio(db, workspace.DEFAULT_PROFILE_ID, workspace.PortfolioCreate(
            name="Overnight", holdings_csv="Symbol,Quantity,Price,Cost Basis\nAAPL,1,100,90\n"))["id"]
        observe(db, "AAPL", datetime(2026, 12, 22, 2, 0, tzinfo=UTC), 105)      # Mon 21:00 ET overnight print
        for now in (datetime(2026, 12, 22, 2, 10, tzinfo=UTC), datetime(2026, 12, 22, 5, 30, tzinfo=UTC)):
            Clock.current = now                                                   # before and after ET midnight
            summary = next(p for p in workspace.workspace(db)["portfolios"] if p["id"] == book)
            assert summary["since_import"] is True, now
            assert Decimal(summary["day_change"]) == Decimal("5"), now           # 105 against the 100 import


def test_activity_starts_at_the_roll_and_prices_reference_the_previous_close():
    start, reference = workspace._trading_day_bounds(datetime(2026, 12, 22, 2, 10, tzinfo=UTC))
    assert reference == datetime(2026, 12, 22, 5, 0, tzinfo=UTC)                  # Tue 00:00 ET
    assert start == datetime(2026, 12, 22, 1, 0, tzinfo=UTC)                      # Mon 20:00 ET
    start, reference = workspace._trading_day_bounds(datetime(2026, 12, 22, 15, 0, tzinfo=UTC))
    assert start == datetime(2026, 12, 22, 1, 0, tzinfo=UTC) and reference == datetime(2026, 12, 22, 5, 0, tzinfo=UTC)


def test_a_same_session_option_fill_keeps_the_overnight_cutoff(temp_db):
    """AC2-8: an option ticket filled on the rolled trading date must not move the activity cutoff back to midnight."""
    from datetime import timedelta

    from backend.paper import transaction
    filled = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)                         # Tue 10:00 ET
    with patch("backend.lists.datetime", Clock), patch("backend.workspace.datetime", Clock):
        Clock.current = datetime(2026, 12, 22, 1, 5, tzinfo=UTC)                # Mon 20:05 ET import
        book = workspace.create_portfolio(temp_db, workspace.DEFAULT_PROFILE_ID, workspace.PortfolioCreate(
            name="Overnight", holdings_csv="Symbol,Quantity,Price,Cost Basis\nAAPL,1,100,90\n"))["id"]
        observe(temp_db, "AAPL", datetime(2026, 12, 21, 20, 59, tzinfo=UTC), 95)
        observe(temp_db, "AAPL", filled, 105)
        Clock.current = filled + timedelta(seconds=30)

        def read():
            item = next(p for p in workspace.workspace(temp_db)["portfolios"] if p["id"] == book)
            return item["since_import"], Decimal(item["day_change"])

        assert read() == (True, Decimal("5"))
        code = "AAPL261224C00100000"
        with transaction(temp_db) as connection:                                # a $100 call bought and marked at cost
            connection.execute("UPDATE paper_accounts SET cash='900' WHERE id=?", (book,))
            connection.execute("INSERT INTO contracts VALUES (?,?,1,'100','1',?)", (book, code, filled.isoformat()))
            connection.execute("INSERT INTO tickets (id,book,code,side,qty,price,status,submitted) "
                               "VALUES ('fixture',?,?,'BUY',1,'1','filled',?)", (book, code, filled.isoformat()))
        assert read() == (True, Decimal("5"))
