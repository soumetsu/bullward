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


# --------------------------------------------------------------------------- opt-in stream wiring
# Stream modules (backend/webull_stream.py, backend/schwab_stream.py) each expose make_transport() returning a
# webull.StreamTransport or None. They are imported lazily so the app starts without them.

STREAM_MODULES = {"webull": "webull_stream", "schwab": "schwab_stream"}


async def make_transport(venue):
    """Build the venue's stream transport, or None when the module is absent, unconfigured or unauthorized."""
    import importlib
    import inspect
    try:
        module = importlib.import_module(f"{__package__}.{STREAM_MODULES[venue]}")
        transport = await asyncio.to_thread(module.make_transport)
        if inspect.isawaitable(transport):
            transport = await transport
    except Exception as error:
        logger.warning("%s stream unavailable (%s); using REST polling.", venue.title(), type(error).__name__)
        return None
    if transport is None:
        logger.warning("%s stream is not configured or not authorized; using REST polling.", venue.title())
    return transport


class L1StreamShim:
    """Present flat L1 stream messages (e.g. Schwab: symbol/bid/ask/last/quote_time_ms) in the Webull raw shape
    that WebullStreamAdapter normalizes. Webull-shaped messages pass through unchanged."""

    def __init__(self, transport):
        self.transport = transport

    async def connect(self):
        await self.transport.connect()

    async def disconnect(self):
        await self.transport.disconnect()

    async def subscribe(self, symbols):
        await self.transport.subscribe(symbols)

    async def unsubscribe(self, symbols):
        await self.transport.unsubscribe(symbols)

    async def receive(self, timeout):
        return to_webull_raw(await self.transport.receive(timeout))


def to_webull_raw(message):
    if not isinstance(message, dict) or "last_trade_time" in message or "basic" in message:
        return message
    quote_time = message.get("quote_time_ms") or message.get("quote_time")
    last = message.get("last") if message.get("last") is not None else message.get("price")
    raw = {key: message[key] for key in ("bid", "ask", "bid_size", "ask_size", "volume") if message.get(key) is not None}
    raw.update(symbol=message.get("symbol") or message.get("id"), price=last,
               last_trade_time=message.get("trade_time_ms") or message.get("time") or quote_time)
    if quote_time is not None:
        raw["quote_time"] = quote_time
    return raw


async def schwab_fallback(symbols):
    """REST fallback for the Schwab stream: Schwab quotes normalized to the Webull L1 contract. Never raises
    (WebullStreamAdapter only tolerates WebullError/OSError from its fallback)."""
    from . import schwab
    from .webull import normalize_stream_message
    try:
        quotes = await schwab.get_client().quotes(list(symbols))
    except Exception as error:
        logger.warning("Schwab REST fallback failed (%s).", type(error).__name__)
        return {}
    out = {}
    for symbol, quote in quotes.items():
        try:
            out[symbol] = {**normalize_stream_message(to_webull_raw(quote), quote.get("recv_ts_ms")), "feed": "schwab"}
        except Exception:
            continue
    return out


async def make_stream_adapter(venue, **options):
    """WebullStreamAdapter over the venue's transport (Schwab via L1StreamShim + Schwab REST fallback), or None."""
    transport = await make_transport(venue)
    if transport is None:
        return None
    if venue == "schwab":
        return WebullStreamAdapter(L1StreamShim(transport), fallback=schwab_fallback, **options)
    return WebullStreamAdapter(transport, **options)
