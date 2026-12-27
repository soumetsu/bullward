"""Prompt 87 X3 (R1 G3): deleting a stopped portfolio must not orphan broker-held, automation-managed exposure."""

from contextlib import closing
import sqlite3

import pytest

from backend import paper_automation as pa, workspace
from backend.database import migrate_database
from backend.paper import transaction


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "delete.sqlite3"
    migrate_database(path)
    workspace.initialize_workspace(path)
    return path


def stopped_book_with_position(db, *, status, venue="webull", linked=True):
    book = workspace.create_portfolio(db, workspace.DEFAULT_PROFILE_ID,
                                      workspace.PortfolioCreate(name="Linked"))["id"]
    run_id = pa.start_automation(db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book=book, mode="sma"))["run"]["id"]
    pa.stop_automation(db, run_id)
    with transaction(db) as connection:
        if linked:
            connection.execute("INSERT INTO sandbox_book VALUES (?, 'fp-test', '{}')", (book,))
        connection.execute(
            """INSERT INTO automation_positions (id, run, book, symbol, code, instrument, venue, quantity,
                   entry_price, exit_plan, created_at, status)
               VALUES ('pos-1', ?, ?, 'AAPL', 'AAPL', 'stock', ?, 5, '100.00', '{}', '2026-12-22T15:00:00Z', ?)""",
            (run_id, book, venue, status))
    return book, run_id


def remaining(db, book):
    with closing(sqlite3.connect(db)) as connection:
        return (connection.execute("SELECT COUNT(*) FROM paper_portfolios WHERE id=?", (book,)).fetchone()[0],
                connection.execute("SELECT COUNT(*) FROM automation_positions WHERE book=?", (book,)).fetchone()[0],
                connection.execute("SELECT COUNT(*) FROM sandbox_book WHERE book=?", (book,)).fetchone()[0])


@pytest.mark.parametrize("status", ["pending", "open", "exiting", "error"])
def test_linked_book_with_managed_position_is_not_deleted(db, status):
    book, _ = stopped_book_with_position(db, status=status)
    with pytest.raises(ValueError, match="automation-managed"):
        workspace.delete_portfolio(db, workspace.DEFAULT_PROFILE_ID, book)
    assert remaining(db, book) == (1, 1, 1)   # plan, position and broker link all kept


def test_webull_venue_position_blocks_even_if_link_row_is_gone(db):
    book, _ = stopped_book_with_position(db, status="open", linked=False)
    with pytest.raises(ValueError, match="automation-managed"):
        workspace.delete_portfolio(db, workspace.DEFAULT_PROFILE_ID, book)


@pytest.mark.parametrize("status", ["closed", "cancelled"])
def test_linked_book_with_only_terminal_positions_is_deleted(db, status):
    book, _ = stopped_book_with_position(db, status=status)
    workspace.delete_portfolio(db, workspace.DEFAULT_PROFILE_ID, book)
    assert remaining(db, book) == (0, 0, 0)


def test_local_book_with_open_local_position_keeps_confirmed_delete(db):
    """A local book's simulated holdings are deleted with it, so nothing is left unmanaged."""
    book, _ = stopped_book_with_position(db, status="open", venue="local", linked=False)
    workspace.delete_portfolio(db, workspace.DEFAULT_PROFILE_ID, book)
    assert remaining(db, book) == (0, 0, 0)
