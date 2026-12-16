from contextlib import closing
from datetime import UTC, datetime
import asyncio
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from backend import main
from backend.market_bars import store_bars


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2027, 11, 26, 18, 10, 5, tzinfo=UTC)


def store(path, timestamp, price):
    row = {
        "time": timestamp,
        "open": price,
        "high": price,
        "low": price,
        "close": price,
        "volume": 5,
    }
    assert store_bars(path, "AAPL", [row], "fixture", "RTH", acquired=Clock.now()) == 1


async def inline(function, *args, **kwargs):
    return function(*args, **kwargs)


class Socket:
    app = main.app

    def __init__(self, path, paper):
        self.path = path
        self.paper = paper
        self.messages = []
        self.steps = 0

    async def accept(self):
        pass

    async def send_json(self, message):
        self.messages.append(message)

    async def receive(self):
        self.steps += 1
        if self.steps == 1:
            before = self.path.stat().st_mtime_ns
            store(self.path, "2027-11-26T17:59:00Z", 222)
            assert self.path.stat().st_mtime_ns == before, "Expected a WAL-only commit"
            rows = main.chart_history("AAPL", "1d", "RTH", self.paper)["candles"]
            assert rows[0]["candle"]["close"] == 222
            return {"type": "websocket.receive", "text": ""}
        return {"type": "websocket.disconnect"}


class FailingSocket(Socket):
    async def receive(self):
        raise RuntimeError("controlled socket failure")


class LiveCandleWalTests(unittest.TestCase):
    def test_primary_and_paper_websockets_see_wal_only_commits(self):
        asyncio.run(self._check_primary_and_paper_websockets())

    async def _check_primary_and_paper_websockets(self):
        temp_root = Path.cwd() / ".bullward-local" / "tmp"
        temp_root.mkdir(parents=True, exist_ok=True)
        original_open_reader = main._open_data_version_reader
        readers = []

        def open_reader(path):
            reader = original_open_reader(path)
            readers.append(reader)
            return reader

        with TemporaryDirectory(dir=temp_root) as directory, patch.dict(
            os.environ,
            INVEST_OBSERVATIONS_DB=str(Path(directory) / "test.sqlite3"),
            INVEST_LIVE_FEED="0",
        ), patch.object(main, "datetime", Clock), patch.object(
            main.asyncio, "to_thread", inline
        ), patch.object(main, "_open_data_version_reader", side_effect=open_reader):
            async with main.app.router.lifespan_context(main.app):
                results = []
                for paper, feed in enumerate((main.app.state.feed, main.app.state.paper_feed)):
                    path = feed.db_path
                    store(path, "2027-11-25T14:30:00Z", 50)
                    store(path, "2027-11-26T14:30:00Z", 101)
                    store(path, "2027-11-26T18:00:00Z", 999)
                    with closing(sqlite3.connect(path)) as retained:
                        retained.execute("BEGIN")
                        self.assertEqual(retained.execute("SELECT COUNT(*) FROM webull_bars").fetchone(), (3,))
                        socket = Socket(path, bool(paper))
                        await main.live_candles(socket, "AAPL", "1d", "RTH", bool(paper), 1)
                        results.append([
                            (message["type"], message["candles"][0]["candle"]["close"])
                            for message in socket.messages
                        ])
                        retained.rollback()
                self.assertEqual(results, [[("snapshot", 101.0), ("update", 222.0)]] * 2)
                failing = FailingSocket(main.app.state.feed.db_path, False)
                with self.assertRaisesRegex(RuntimeError, "controlled socket failure"):
                    await main.live_candles(failing, "AAPL", "1d", "RTH", False, 1)
                self.assertEqual(main.app.state.feed.viewers, 0)
                self.assertEqual(len(readers), 3)
                for reader in readers:
                    with self.assertRaises(sqlite3.ProgrammingError):
                        reader.execute("PRAGMA data_version")


if __name__ == "__main__":
    unittest.main()
