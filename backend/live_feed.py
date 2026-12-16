"""Poll read-only Webull stock snapshots and record changes for the dashboard."""

import asyncio
from datetime import UTC, datetime
import logging

from .observations import record_observation
from .market_bars import SESSIONS, store_bars
from .webull import WebullError, WebullStreamAdapter, snapshot_async, stock_minutes

SYMBOL = "AAPL"
logger = logging.getLogger(__name__)


async def fetch_snapshot(symbol):
    return await snapshot_async(symbol)


class LiveFeed:
    def __init__(self, db_path, symbol=SYMBOL, *, stream: WebullStreamAdapter | None = None):
        self.db_path = db_path
        self.symbol = symbol
        self.status = "disabled"
        self.bars = {name: "disabled" for name in SESSIONS}
        self.refresh = asyncio.Event()
        self.retry_quote = asyncio.Event()
        self.viewers = 0
        self.refresh_rates = {}
        self.viewed = asyncio.Event()
        self.stream = stream

    async def _record_quote(self, message):
        received_ms = message.get("recv_ts_ms")
        received = (datetime.fromtimestamp(received_ms / 1000, UTC)
                    if isinstance(received_ms, (int, float)) else datetime.now(UTC))
        await asyncio.to_thread(record_observation, self.db_path, message, received)
        self.status = "live" if not self.stream or self.stream.mode == "streaming" else "polling"

    async def run_bars(self, *, paper=False):
        """Keep permission failures isolated. Overnight can require a separate entitlement."""
        while True:
            if paper and not self.viewers:
                self.viewed.clear()
                await self.viewed.wait()
            self.refresh.clear()
            for session in SESSIONS:
                self.bars[session] = "connecting"
                try:
                    rows = await asyncio.to_thread(stock_minutes, self.symbol, session, paper=paper)
                    origin = "Webull PaperTrade" if paper else "Webull OpenAPI"
                    await asyncio.to_thread(store_bars, self.db_path, self.symbol, rows, origin, session)
                    self.bars[session] = "updated"
                except WebullError as error:
                    self.bars[session] = error.status
                    if session == "RTH" and error.status in ("unauthorized", "token", "unconfigured"):
                        self.bars.update(dict.fromkeys(SESSIONS, error.status))
                        break
                except Exception as error:
                    self.bars[session] = "unavailable"
                    logger.warning("Webull candle refresh failed (%s).", type(error).__name__)
                await asyncio.sleep(1)
            await asyncio.sleep(10)
            try:
                await asyncio.wait_for(self.refresh.wait(), 50 if "updated" in self.bars.values() else 890)
            except TimeoutError:
                pass

    async def run(self, fetch=fetch_snapshot, delay=5):
        self.status = "connecting"
        if self.stream is not None and fetch is fetch_snapshot:
            await self.stream.subscribe(self.symbol)
            try:
                await self.stream.run(self._record_quote)
            finally:
                await self.stream.unsubscribe(self.symbol)
            return
        while True:
            self.retry_quote.clear()
            try:
                message = await fetch(self.symbol)
                await self._record_quote(message)
                await asyncio.sleep(min([delay, *self.refresh_rates.values()]))
            except WebullError as error:
                if self.status != error.status:
                    logger.warning("%s", error)
                self.status = error.status
                await asyncio.sleep(10)
                try:
                    timeout = 890 if self.status in ("subscription", "forbidden") else 50
                    await asyncio.wait_for(self.retry_quote.wait(), timeout)
                except TimeoutError:
                    pass
            except Exception as error:
                self.status = "disconnected"
                logger.warning("Could not record Webull snapshot (%s).", type(error).__name__)
                await asyncio.sleep(15)
