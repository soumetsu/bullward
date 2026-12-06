"""Poll read-only Webull stock snapshots and record changes for the dashboard."""

import asyncio
from datetime import UTC, datetime
import logging

from .observations import record_observation
from .webull import WebullError, snapshot

SYMBOL = "AAPL"
logger = logging.getLogger(__name__)


async def fetch_snapshot(symbol):
    return await asyncio.to_thread(snapshot, symbol)


class LiveFeed:
    def __init__(self, db_path):
        self.db_path = db_path
        self.status = "disabled"

    async def run(self, fetch=fetch_snapshot, delay=5):
        self.status = "connecting"
        while True:
            try:
                message = await fetch(SYMBOL)
                await asyncio.to_thread(record_observation, self.db_path, message, datetime.now(UTC))
                self.status = "live"
                await asyncio.sleep(delay)
            except WebullError as error:
                if self.status != error.status:
                    logger.warning("%s", error)
                self.status = error.status
                await asyncio.sleep(900 if self.status in ("subscription", "forbidden") else 60)
            except Exception as error:
                self.status = "disconnected"
                logger.warning("Could not record Webull snapshot (%s).", type(error).__name__)
                await asyncio.sleep(15)
