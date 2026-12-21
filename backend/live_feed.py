"""Record live Level 1 stock quotes for the dashboard and engines.

Default source: the Schwab stream when Schwab is authorized (data_source.Resolver), shared by every quote
feed through one WebullStreamAdapter. When the stream is down the adapter polls REST (Schwab, then Webull for
anything Schwab did not return); when Schwab is unauthorized, expired or cooling down, each feed polls Webull
snapshots directly and switches back once Schwab can serve again. Every stored observation names the
provider that produced it ("provider": "schwab" | "webull") and keeps recv_ts_ms from actual receipt.
"""

import asyncio
from datetime import UTC, datetime
import logging

from .observations import record_observation
from .market_bars import SESSIONS, store_bars
from .webull import WebullError, WebullStreamAdapter, snapshot_async, stock_minutes, valid_ms

# Always-on quote/bar feed and the Dashboard market mark. SPY is the broad-market benchmark; every other
# symbol gets an on-demand chart feed while it is viewed.
SYMBOL = "SPY"
STREAM_CHECK_SECONDS = 15.0
STREAM_RETRY_SECONDS = (1.0, 30.0)   # first and maximum wait before retrying a stream that raised
logger = logging.getLogger(__name__)


async def fetch_snapshot(symbol):
    return await snapshot_async(symbol)


def _always():
    return True


class LiveFeed:
    def __init__(self, db_path, symbol=SYMBOL, *, stream: WebullStreamAdapter | None = None,
                 stream_venue: str | None = None, stream_ok=None, shared: bool = False):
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
        self.stream_venue = stream_venue or ("webull" if stream is not None else None)
        # Local, non-blocking check: may the stream serve right now? (Schwab: authorized and not cooling down.)
        self.stream_ok = stream_ok or _always
        # shared=True: another feed runs the adapter; this feed only subscribes its symbol to it.
        self.shared = shared
        self.provider = None
        self.fallback_reason = None
        self._polling = False

    def _provider(self, message):
        feed = message.get("feed")
        if feed:
            return feed
        if self.stream is not None and not self._polling and self.stream.mode == "streaming":
            return self.stream_venue
        return "webull"

    async def _record_quote(self, message):
        provider = self._provider(message)
        message = {**{key: value for key, value in message.items() if key != "feed"}, "provider": provider}
        received_ms = message.get("recv_ts_ms")
        received = (datetime.fromtimestamp(received_ms / 1000, UTC)
                    if valid_ms(received_ms) else datetime.now(UTC))
        await asyncio.to_thread(record_observation, self.db_path, message, received)
        if message.get("id", self.symbol) == self.symbol:
            self.provider = provider
            streaming = self.stream is not None and not self._polling and self.stream.mode == "streaming"
            self.status = "live" if self.stream is None or streaming else "polling"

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
        if self.stream is None or fetch is not fetch_snapshot:
            await self._poll(fetch, delay)
            return
        backoff = STREAM_RETRY_SECONDS[0]
        while True:
            if self.stream_ok():
                self.fallback_reason = None
                try:
                    await self._run_stream()
                    backoff = STREAM_RETRY_SECONDS[0]
                except Exception as error:
                    # A socket error must not end this feed for good: report it, back off, retry.
                    self.status = "disconnected"
                    self.provider = None
                    logger.warning("%s stream failed (%s); retrying in %gs.", self.symbol, type(error).__name__, backoff)
                    await asyncio.sleep(backoff)
                    backoff = min(STREAM_RETRY_SECONDS[1], backoff * 2)
            else:
                self.fallback_reason = _stream_blocker(self.stream_venue)
                if self.provider != "webull":
                    logger.warning("%s quotes poll Webull (%s).", self.symbol, self.fallback_reason or "stream unavailable")
                await self._poll(fetch, delay, until=self.stream_ok)

    async def _run_stream(self):
        """Serve from the stream until stream_ok() turns false (token expired, cooldown) or the task ends."""
        await self.stream.subscribe(self.symbol)
        task = None if self.shared else asyncio.create_task(self.stream.run(self._record_quote))
        try:
            while True:
                if task is None:
                    self.status = "live" if self.stream.mode == "streaming" else "polling"
                    # Not streaming: the adapter's REST fallback may be Schwab or Webull per quote; do not claim one.
                    self.provider = self.stream_venue if self.stream.mode == "streaming" else None
                    await asyncio.sleep(STREAM_CHECK_SECONDS)
                else:
                    done, _ = await asyncio.wait({task}, timeout=STREAM_CHECK_SECONDS)
                    if done:
                        task.result()
                        return
                if not self.stream_ok():
                    return
        finally:
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await self.stream.unsubscribe(self.symbol)

    async def _poll(self, fetch, delay, until=None):
        self._polling = self.stream is not None
        try:
            await self._poll_loop(fetch, delay, until)
        finally:
            self._polling = False

    async def _poll_loop(self, fetch, delay, until):
        while True:
            if until is not None and until():
                return
            self.retry_quote.clear()
            try:
                message = await fetch(self.symbol)
                await self._record_quote(message)
                await asyncio.sleep(min([delay, *self.refresh_rates.values()]))
            except WebullError as error:
                if self.status != error.status:
                    logger.warning("%s", error)
                self.status = error.status
                timeout = 890 if self.status in ("subscription", "forbidden") else 50
                if until is None:
                    await asyncio.sleep(10)
                else:
                    # Waiting to switch back to the stream (e.g. after a Schwab login): check at the stream interval.
                    timeout = STREAM_CHECK_SECONDS
                try:
                    await asyncio.wait_for(self.retry_quote.wait(), timeout)
                except TimeoutError:
                    pass
            except Exception as error:
                self.status = "disconnected"
                logger.warning("Could not record Webull snapshot (%s).", type(error).__name__)
                await asyncio.sleep(15)


def _stream_blocker(venue):
    if venue != "schwab":
        return None
    from . import data_source
    return data_source.get_resolver().schwab_blocker() or ("override" if data_source.configured_mode() == "webull" else None)


def schwab_stream_ok():
    """LiveFeed.stream_ok for the Schwab stream: authorized, not cooling down, not overridden to Webull."""
    from . import data_source
    return data_source.schwab_usable()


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
    raw = {}
    for key in ("bid", "ask", "bid_size", "ask_size", "volume"):
        value = message.get(key)
        if value is None:
            continue
        # Outside regular hours providers can send 0 for bid/ask while last is valid; drop non-positive quotes so
        # normalize_snapshot preserves the last price instead of discarding the whole quote.
        if key in ("bid", "ask") and isinstance(value, (int, float)) and not isinstance(value, bool) and value <= 0:
            continue
        raw[key] = value
    raw.update(symbol=message.get("symbol") or message.get("id"), price=last,
               last_trade_time=message.get("trade_time_ms") or message.get("time") or quote_time)
    if quote_time is not None:
        raw["quote_time"] = quote_time
    if message.get("delayed"):
        raw["delayed"] = True
    if valid_ms(message.get("recv_ts_ms")):
        raw["recv_ts_ms"] = message["recv_ts_ms"]  # receipt stamped by the transport when the frame arrived
    return raw


async def schwab_fallback(symbols):
    """REST fallback while the Schwab stream is down: Schwab quotes when Schwab can serve, Webull snapshots for
    anything else, each labeled with its provider ("feed"). Never raises (WebullStreamAdapter only tolerates
    WebullError/OSError from its fallback)."""
    from . import data_source, schwab
    from .webull import normalize_stream_message, snapshots_async
    resolver = data_source.get_resolver()
    out = {}
    if resolver.schwab_usable():
        try:
            quotes = await schwab.get_client().quotes(list(symbols))
            resolver.note_success()
        except Exception as error:
            resolver.note_failure(error)
            logger.warning("Schwab REST fallback failed (%s); trying Webull.", type(error).__name__)
            quotes = {}
        for symbol, quote in quotes.items():
            try:
                out[symbol] = {**normalize_stream_message(to_webull_raw(quote), quote.get("recv_ts_ms")), "feed": "schwab"}
            except Exception:
                continue
    missing = tuple(symbol for symbol in symbols if symbol not in out)
    if missing:
        try:
            webull_quotes = await snapshots_async(missing)
        except Exception as error:
            logger.warning("Webull REST fallback failed (%s).", type(error).__name__)
            webull_quotes = {}
        for symbol, quote in webull_quotes.items():
            out[symbol] = {**quote, "feed": "webull"}
    return out


async def make_stream_adapter(venue, **options):
    """WebullStreamAdapter over the venue's transport (Schwab via L1StreamShim + Schwab REST fallback), or None."""
    transport = await make_transport(venue)
    if transport is None:
        return None
    if venue == "schwab":
        # Cap reconnect backoff so REST fallback quotes keep flowing about every 10 s while the stream is down.
        options.setdefault("max_backoff", 10.0)
        return WebullStreamAdapter(L1StreamShim(transport), fallback=schwab_fallback, **options)
    return WebullStreamAdapter(transport, **options)
