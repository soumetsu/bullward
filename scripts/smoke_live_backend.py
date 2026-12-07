"""Run the dashboard backend with a controllable upstream for the browser smoke check."""

import asyncio
from datetime import datetime
from pathlib import Path
import sys
from unittest.mock import patch

import uvicorn

from backend.live_feed import LiveFeed
from backend.main import app


def frame(time, price, volume):
    stamp = datetime.fromisoformat(f"2026-11-09T{time}Z")
    return {"id": "AAPL", "time": int(stamp.timestamp() * 1000), "price": price, "day_volume": volume}


class FixtureClient:
    def __init__(self, directory):
        self.directory = directory
        self.frames = iter([
            (None, frame("14:30:05", 100, 1_000)),
            (None, frame("14:31:05", 102, 1_010)),
            ("update", frame("14:31:35", 104, 1_015)),
            ("next", frame("14:32:05", 101, 1_025)),
        ])

    async def __call__(self, symbol):
        marker, message = next(self.frames, ("finish", None))
        while marker and not (self.directory / marker).exists():
            await asyncio.sleep(0.2)
        return message


async def run_until_disconnected(feed, directory, fixture, run_feed):
    task = asyncio.create_task(run_feed(feed, FixtureClient(directory), delay=0.05) if fixture else run_feed(feed))
    try:
        while not (directory / "disconnect").exists():
            await asyncio.sleep(0.2)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        feed.status = "disconnected"


if __name__ == "__main__":
    port, directory, mode = sys.argv[1:]
    fixture = mode == "fixture"
    if fixture:
        app.state.source_label = "Constructed smoke test data"
    original_run = LiveFeed.run

    async def run(feed):
        await run_until_disconnected(feed, Path(directory), fixture, original_run)

    async def offline_bars(feed, *, paper=False):
        await asyncio.Event().wait()

    with patch.object(LiveFeed, "run", run), patch.object(LiveFeed, "run_bars", offline_bars):
        uvicorn.run(app, host="127.0.0.1", port=int(port))
