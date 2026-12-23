"""Prompt 87 G15 (R1): a chart socket rebuilds on a new minute or a change in its own inputs, not on every write."""

from contextlib import closing
from datetime import UTC, datetime
import sqlite3
from unittest.mock import patch

from backend import main
from backend.observations import initialize_database, record_observation


def observe(db, ticker, price, second):
    when = datetime(2026, 12, 22, 15, 0, second, tzinfo=UTC)
    record_observation(db, {"id": ticker, "time": int(when.timestamp() * 1000), "price": price}, when)


class Clock(datetime):
    current = datetime(2026, 12, 22, 15, 0, 30, tzinfo=UTC)

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


def test_unrelated_writes_do_not_rebuild_but_own_inputs_and_new_minutes_do(tmp_path):
    db = tmp_path / "chart.sqlite3"
    initialize_database(db)
    observe(db, "AAPL", 100, 1)
    with patch("backend.main.datetime", Clock), closing(main._open_data_version_reader(db)) as reader:
        revision, stale = main._chart_revision(reader, "AAPL", None)
        assert stale                                     # first frame
        assert main._chart_revision(reader, "AAPL", revision) == (revision, False)
        observe(db, "MSFT", 50, 2)                       # another symbol's write
        revision, stale = main._chart_revision(reader, "AAPL", revision)
        assert not stale
        observe(db, "AAPL", 101, 3)                      # this chart's input
        revision, stale = main._chart_revision(reader, "AAPL", revision)
        assert stale
        Clock.current = datetime(2026, 12, 22, 15, 1, 5, tzinfo=UTC)
        revision, stale = main._chart_revision(reader, "AAPL", revision)
        assert stale                                     # minute boundary


def test_unknown_fingerprint_rebuilds_on_every_write(tmp_path):
    db = tmp_path / "chart.sqlite3"
    initialize_database(db)
    with closing(main._open_data_version_reader(db)) as reader, \
            patch.object(main, "_chart_fingerprint", return_value=None):
        revision, _ = main._chart_revision(reader, "AAPL", None)
        observe(db, "MSFT", 50, 2)
        assert main._chart_revision(reader, "AAPL", revision)[1] is True


def test_a_late_event_for_an_earlier_time_rebuilds(tmp_path):
    """AC-7: a late arrival (or a revision row) has an older source time than the newest event, so only the
    receipt order shows it."""
    db = tmp_path / "chart.sqlite3"
    initialize_database(db)
    observe(db, "AAPL", 100, 10)
    Clock.current = datetime(2026, 12, 22, 15, 0, 30, tzinfo=UTC)
    with patch("backend.main.datetime", Clock), closing(main._open_data_version_reader(db)) as reader:
        revision, _ = main._chart_revision(reader, "AAPL", None)
        late = datetime(2026, 12, 22, 15, 0, 2, tzinfo=UTC)
        record_observation(db, {"id": "AAPL", "time": int(late.timestamp() * 1000), "price": 115},
                           datetime(2026, 12, 22, 15, 0, 25, tzinfo=UTC))
        assert main._chart_revision(reader, "AAPL", revision)[1] is True


def test_the_reader_can_be_probed_from_a_worker_thread(tmp_path):
    import asyncio
    db = tmp_path / "chart.sqlite3"
    initialize_database(db)
    with closing(main._open_data_version_reader(db)) as reader:
        revision, stale = asyncio.run(asyncio.to_thread(main._chart_revision, reader, "AAPL", None))
    assert stale and revision[2] is not None


def test_a_receipt_committed_out_of_order_rebuilds(tmp_path):
    """AC2-5: a quote whose source time and receipt time are both older than the newest row, committed after it, is
    neither the newest by source time nor by receipt time; the commit-order probe still sees it."""
    db = tmp_path / "chart.sqlite3"
    initialize_database(db)
    observe(db, "AAPL", 100, 20)
    Clock.current = datetime(2026, 12, 22, 15, 0, 30, tzinfo=UTC)
    with patch("backend.main.datetime", Clock), closing(main._open_data_version_reader(db)) as reader:
        revision, _ = main._chart_revision(reader, "AAPL", None)
        observe(db, "AAPL", 130, 5)                      # earlier source time and earlier receipt time
        revision, stale = main._chart_revision(reader, "AAPL", revision)
        assert stale
        observe(db, "MSFT", 50, 6)                       # other symbols still do not rebuild this chart
        assert main._chart_revision(reader, "AAPL", revision)[1] is False


def test_an_empty_database_does_not_rebuild_on_unrelated_writes(tmp_path):
    db = tmp_path / "chart.sqlite3"
    initialize_database(db)
    Clock.current = datetime(2026, 12, 22, 15, 0, 30, tzinfo=UTC)
    with patch("backend.main.datetime", Clock), closing(main._open_data_version_reader(db)) as reader:
        revision, _ = main._chart_revision(reader, "AAPL", None)
        observe(db, "MSFT", 50, 6)
        assert main._chart_revision(reader, "AAPL", revision)[1] is False
