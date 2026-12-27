"""Prompt 87 AS-12 follow-up: automated Webull and local option entries warm the cluster check's daily returns on a
reader before the submission transaction, so a restart never leaves the recheck on the curated groups."""

from unittest.mock import patch

from backend import paper_automation as pa, venues
from backend.paper import transaction


def test_the_job_symbol_is_warmed_before_the_write_transaction(temp_db):
    run = pa.start_automation(temp_db, pa.AutomationStart(legacy_mode=True, book="live", symbol="SPY", symbols=["SPY"]))["run"]["id"]
    with transaction(temp_db) as connection:
        connection.execute("INSERT INTO paper_automation_jobs (id, run_id, book, symbol, interval, strategy, candle, "
                           "cutoff, status) VALUES ('job-1', ?, 'live', 'GLD', '1m', 'sma', '2026-12-22T15:00:00Z', "
                           "'2026-12-22T15:01:00Z', 'pending')", (run,))
    calls = []
    with patch.object(pa, "_warm_returns", lambda db, book, symbol: calls.append((book, symbol))):
        venues._warm_entry_returns(temp_db, "live", "job-1")
        venues._warm_entry_returns(temp_db, "live", "missing-job")
    assert calls == [("live", "GLD")]


def test_both_automated_buy_paths_warm_before_their_transaction():
    import inspect
    source = inspect.getsource(venues)
    assert source.count("_standing_entry_check(db, book, job)\n                _warm_entry_returns(db, book, job)") == 2
