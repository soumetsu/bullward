"""Read US stock snapshots and historical candles from Webull OpenAPI."""

import argparse
import asyncio
import atexit
import base64
from collections import deque
from concurrent.futures import Future, wait
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
import hmac
from hashlib import sha256
from itertools import count
import json
from math import isfinite
from pathlib import Path
import re
from threading import Condition, RLock, Thread
import time
from typing import Awaitable, Callable, Protocol
from urllib.parse import quote
from uuid import uuid4
from weakref import WeakKeyDictionary

import httpx2 as httpx

from .observations import DEFAULT_DB_PATH, initialize_database, record_observation
from .settings import setting


HOST = "api.webull.com"
PAPER_HOST = "api.sandbox.webull.com"
SNAPSHOTS = "/market-data/stocks/snapshots/list"
BARS = "/market-data/stocks/bars/list"
STREAM_SUBSCRIBE = "/market-data/streaming/subscribe"
STREAM_UNSUBSCRIBE = "/market-data/streaming/unsubscribe"
HTTP_TIMEOUT = httpx.Timeout(4.0, connect=2.0)
HTTP_LIMITS = httpx.Limits(max_connections=12, max_keepalive_connections=8, keepalive_expiry=30.0)
MAX_BATCH_SIZE = 100
ERRORS = {
    "unconfigured": "Set WEBULL_API_KEY and WEBULL_API_SECRET locally.",
    "unauthorized": "Webull rejected authentication. Check the OpenAPI credentials and UTC clock.",
    "token": "Webull requires a verified access token. See docs/webull.md.",
    "forbidden": "Webull denied access. Check the OpenAPI US stock market data subscription and permissions.",
    "subscription": "Webull reports MARKET_DATA_NOT_SUBSCRIBED. Check US stock snapshot access for this OpenAPI key.",
    "limited": "Webull rate limit reached. Retry later.",
    "unavailable": "Webull could not be reached or returned a service error.",
    "empty": "Webull returned no matching stock snapshot.",
    "invalid": "Webull returned an invalid snapshot or rejected the request.",
    "production_path_blocked": "Production Webull trading and account paths are fenced; only market data is allowed.",
}


class WebullError(Exception):
    """``sent`` is False only when the request provably never left this process. ``answer`` is the start of what the paper
    account said about a refused request. It is unchecked text: never log it or show it as it is (venues.refusal)."""

    def __init__(self, status, http_status=None, sent=True, answer=b""):
        self.answer = answer
        self.http_status = http_status
        self.sent = sent
        self.status = status
        suffix = f" (HTTP {http_status})" if http_status else ""
        super().__init__(ERRORS[status] + suffix)


class StreamUnavailable(RuntimeError):
    """The optional streaming transport is disconnected or stale."""


class StreamTransport(Protocol):
    """Thin boundary around Webull MQTT (or a deterministic test transport)."""

    async def connect(self) -> None: ...
    async def disconnect(self) -> None: ...
    async def subscribe(self, symbols: tuple[str, ...]) -> None: ...
    async def unsubscribe(self, symbols: tuple[str, ...]) -> None: ...
    async def receive(self, timeout: float) -> dict: ...


_client: httpx.AsyncClient | None = None

# Queue order within a lane: protective orders and exit quotes first, then other orders, then routine reads.
PROTECTIVE, ORDER, ROUTINE = 0, 1, 2
_priority = ContextVar("webull_priority", default=ROUTINE)


@contextmanager
def priority(level):
    """Queue this context's Webull requests ahead of routine ones."""
    token = _priority.set(level)
    try:
        yield
    finally:
        _priority.reset(token)


MAX_JUMPS = 3          # a waiting request is overtaken at most this many times in a row
QUEUE_SECONDS = 20.0   # a trading request that has not started by then is withdrawn unsent


class _Queue:
    """Priority queue with bounded waiting: after MAX_JUMPS overtakes the oldest waiting job goes next."""

    def __init__(self):
        self._ready, self._levels, self._order, self._jumps = Condition(), {}, count(), 0

    def put(self, level, job):
        with self._ready:
            self._levels.setdefault(level, deque()).append((next(self._order), job))
            self._ready.notify()

    def get(self):
        with self._ready:
            self._ready.wait_for(self.qsize)
            waiting = {level: jobs for level, jobs in self._levels.items() if jobs}
            best, oldest = min(waiting), min(waiting, key=lambda level: waiting[level][0][0])
            self._jumps = self._jumps + 1 if best != oldest else 0
            if self._jumps > MAX_JUMPS:
                best, self._jumps = oldest, 0
            return waiting[best].popleft()[1]

    def drain(self):
        with self._ready:
            jobs = [job for level in sorted(self._levels) for _, job in self._levels[level]]
            self._levels.clear()
            return jobs

    def qsize(self):
        return sum(map(len, self._levels.values()))


class _HttpPool:
    """Own one event loop so sync callers can safely reuse one AsyncClient pool."""

    name = "webull-httpx"
    queue_seconds = None

    @property
    def _current(self):
        return _client

    @_current.setter
    def _current(self, value):
        global _client
        _client = value

    def __init__(self):
        self._lock = RLock()
        self._loop = None
        self._thread = None
        self._transport = None
        self._jobs = _Queue()
        self._closing = self._final = False

    def _start(self):
        # Create the loop and thread under one lock hold. Publishing the loop from inside the new thread let a
        # second concurrent caller see `_loop is None` and start a second thread: two loops then shared one
        # AsyncClient, and about half of all later requests failed with "bound to a different event loop".
        with self._lock:
            if self._loop is not None and self._thread and self._thread.is_alive():
                return self._loop
            loop = asyncio.new_event_loop()
            self._loop = loop

            def serve():
                asyncio.set_event_loop(loop)
                while True:
                    job = self._jobs.get()
                    if job is None:
                        break
                    coroutine, future = job
                    if future.set_running_or_notify_cancel():
                        try:
                            future.set_result(loop.run_until_complete(coroutine))
                        except BaseException as error:
                            future.set_exception(error)
                    else:
                        coroutine.close()      # withdrawn before it started: nothing was sent
                loop.close()

            self._thread = Thread(target=serve, name=self.name, daemon=True)
            self._thread.start()
            return loop

    async def client(self):
        if self._current is None:
            self._current = httpx.AsyncClient(timeout=HTTP_TIMEOUT, limits=HTTP_LIMITS,
                                              follow_redirects=False,
                                              transport=self._transport or _http_pool._transport,
                                              trust_env=False)
        return self._current

    def submit(self, coroutine, level=None):
        with self._lock:
            # A lane that is shutting down takes no work; once its thread has ended, a new request restarts it.
            if self._final or (self._closing and self._thread and self._thread.is_alive()):
                coroutine.close()
                raise WebullError("unavailable", sent=False)
            self._closing = False
            self._start()
            future = Future()
            self._jobs.put(_priority.get() if level is None else level, (coroutine, future))
        return future

    def _withdraw(self, future):
        """Give up on a request that waited too long. One that already started is left to finish."""
        if future.cancel():
            raise WebullError("unavailable", sent=False)

    def run(self, coroutine, level=None):
        future = self.submit(coroutine, level)
        if self.queue_seconds is not None and not wait([future], self.queue_seconds).done:
            self._withdraw(future)
        return future.result()

    async def await_result(self, coroutine, level=None):
        if self._loop is not None and asyncio.get_running_loop() is self._loop:
            return await coroutine
        future, started = self.submit(coroutine, level), time.monotonic()
        while not future.done():
            await asyncio.sleep(0.001)
            if self.queue_seconds is not None and time.monotonic() - started > self.queue_seconds \
                    and not future.running():
                self._withdraw(future)
        return future.result()

    def install_transport(self, transport):
        async def replace():
            if self._current is not None:
                await self._current.aclose()
            self._current = None
            self._transport = transport

        self.run(replace())

    def _stop(self, final):
        """Refuse new work, fail what is still queued as unsent, and let the running request finish."""
        async def shutdown():
            if self._current is not None:
                await self._current.aclose()
                self._current = None

        with self._lock:
            self._final = self._final or final
            thread = self._thread
            if self._loop is None or not thread or not thread.is_alive():
                self._current = None
                return None
            if not self._closing:
                self._closing = True
                for coroutine, future in self._jobs.drain():
                    coroutine.close()
                    if future.set_running_or_notify_cancel():
                        future.set_exception(WebullError("unavailable", sent=False))
                self._jobs.put(PROTECTIVE, (shutdown(), Future()))
                self._jobs.put(ROUTINE, None)
            return thread

    def close(self, final=False):
        return _join([self._stop(final)], 5)

    async def aclose(self):
        thread = self._stop(False)
        while thread and thread.is_alive():
            await asyncio.sleep(0.001)


class _OrderPool(_HttpPool):
    """A separate lane for /trading/* so an order, cancel or fill check never waits behind market data."""

    name = "webull-orders"
    queue_seconds = QUEUE_SECONDS
    _current = None


_http_pool = _HttpPool()
_order_pool = _OrderPool()


def _join(threads, timeout):
    """Wait for these lane threads within one shared limit; True when every one has ended."""
    deadline = time.monotonic() + max(0, timeout)
    for thread in filter(None, threads):
        thread.join(max(0, deadline - time.monotonic()))
    return not any(thread and thread.is_alive() for thread in threads)


def _lane(path):
    return _order_pool if path.startswith("/trading/") else _http_pool


def install_http_transport(transport=None):
    """Test hook: replace the pooled clients' transport (e.g. MockTransport)."""
    _http_pool.install_transport(transport)
    _order_pool.install_transport(transport)


def close_http_client(final=False, timeout=5):
    """Close the pooled AsyncClients and their private compatibility loops: queued requests end as unsent and the running
    ones get ``timeout`` seconds in total. True when both lanes have ended. ``final`` (process exit) keeps them shut."""
    return _join([_order_pool._stop(final), _http_pool._stop(final)], timeout)


async def aclose_http_client():
    await _order_pool.aclose()
    await _http_pool.aclose()


atexit.register(close_http_client, final=True)


def signed_headers(path, params, key, secret, timestamp, nonce, body=None, *, host=HOST):
    headers = {
        "host": host, "x-app-key": key, "x-timestamp": timestamp,
        "x-signature-algorithm": "HMAC-SHA256", "x-signature-version": "1.0",
        "x-signature-nonce": nonce,
    }
    pairs = "&".join(f"{k}={v}" for k, v in sorted((params | headers).items()))
    suffix = "&" + sha256(body).hexdigest().upper() if body else ""
    payload = quote(f"{path}&{pairs}{suffix}", safe="").encode()
    signature = hmac.digest((secret + "&").encode(), payload, "sha256")
    return {**headers, "x-signature": base64.b64encode(signature).decode(), "x-version": "v3"}


def _number(row, *keys, integer=False):
    for key in keys:
        if row.get(key) not in (None, ""):
            value = int(str(row[key])) if integer else float(str(row[key]))
            if (not integer and not isfinite(value)) or value < 0:
                raise ValueError
            return value
    return None


def valid_ms(value):
    """A usable epoch-milliseconds stamp: a real finite positive number (bool and NaN/inf are rejected)."""
    return not isinstance(value, bool) and isinstance(value, (int, float)) and isfinite(value) and value > 0


def normalize_snapshot(rows, ticker, recv_ts_ms=None):
    if not isinstance(rows, list):
        raise WebullError("invalid")
    matches = [row for row in rows if isinstance(row, dict) and row.get("symbol") == ticker]
    if not matches:
        raise WebullError("empty")
    if len(matches) != 1:
        raise WebullError("invalid")
    row = matches[0]
    try:
        price = float(str(row.get("last") if row.get("last") is not None else row["price"]))
        millis = int(str(row.get("last_trade_time", row.get("time"))))
        if not isfinite(price) or price <= 0 or millis < 1_000_000_000_000:
            raise ValueError
        datetime.fromtimestamp(millis / 1000, UTC)
        bid = _number(row, "bid", "bid_price")
        ask = _number(row, "ask", "ask_price")
        bid_size = _number(row, "bid_size", integer=True)
        ask_size = _number(row, "ask_size", integer=True)
        quote_time = _number(row, "quote_time_ms", "quote_time", integer=True) or millis
        if quote_time < 1_000_000_000_000 or (bid is not None and bid <= 0) or (ask is not None and ask <= 0):
            raise ValueError
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        raise WebullError("invalid") from None
    received = int(time.time() * 1000) if recv_ts_ms is None else int(recv_ts_ms)
    message = {
        "id": ticker, "price": price, "time": millis, "kind": "stock_snapshot",
        "bid": bid, "ask": ask, "bid_size": bid_size, "ask_size": ask_size,
        "last": price, "quote_time_ms": quote_time, "recv_ts_ms": received,
    }
    if row.get("delayed"):
        message["delayed"] = True   # e.g. a delayed Schwab quote: keep the flag through storage
    volume = str(row.get("volume", ""))
    if volume.isascii() and volume.isdecimal() and len(volume) <= 19:
        message["day_volume"] = int(volume)
    return message


# Prompt 87 fence: the production host serves these exact market-data routes only (method, canonical path).
# Trading and account paths (/trading/*, orders, accounts) reach production only through the future locked
# live gateway; anything else, including non-canonical spellings of an allowed path, is refused before signing.
PRODUCTION_ROUTES = frozenset({
    ("GET", SNAPSHOTS), ("POST", BARS),
    ("GET", "/market-data/options/snapshots/list"), ("GET", "/market-data/crypto/snapshots/list"),
    ("GET", "/market-data/fundamentals/fund-dividends/get"),
    ("GET", "/market-data/fundamentals/fund-splits/get"),
    ("GET", "/market-data/fundamentals/dividend-calendars/list"),
})


async def _market_request_in_pool(path, params, body=None, *, paper=False):
    if not paper and (("GET" if body is None else "POST"), path) not in PRODUCTION_ROUTES:
        raise WebullError("production_path_blocked")
    host, prefix = (PAPER_HOST, "WEBULL_PAPER_") if paper else (HOST, "WEBULL_")
    key, secret = setting(prefix + "API_KEY"), setting(prefix + "API_SECRET")
    if not key or not secret:
        raise WebullError("unconfigured", sent=False)
    headers = signed_headers(path, params, key, secret,
                             datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), uuid4().hex, body, host=host)
    if token := setting(prefix + "ACCESS_TOKEN"):
        headers["x-access-token"] = token
    try:
        client = await _lane(path).client()
        if body is not None:
            headers["Content-Type"] = "application/json"
        response = await client.request("GET" if body is None else "POST", f"https://{host}{path}",
                                        params=params if body is None else None, content=body, headers=headers)
        if response.status_code != 200:
            detail = response.content[:8192].lower()
            if response.status_code == 401 and b"x-access-token" in detail:
                raise WebullError("token", 401)
            if response.status_code == 403 and b"market_data_not_subscribed" in detail:
                raise WebullError("subscription", 403)
            status = {401: "unauthorized", 403: "forbidden", 429: "limited"}.get(
                response.status_code, "unavailable" if response.status_code >= 500 else "invalid")
            raise WebullError(status, response.status_code, answer=response.content[:4096] if paper else b"")
        if len(response.content) > 1_000_000:
            raise WebullError("invalid")
        rows = response.json()
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        raise WebullError("unavailable", sent=False) from None
    except httpx.HTTPError:
        raise WebullError("unavailable") from None
    except (ValueError, UnicodeError):
        raise WebullError("invalid") from None
    return rows


async def market_request_async(path, params, body=None, *, paper=False):
    return await _lane(path).await_result(_market_request_in_pool(path, params, body, paper=paper))


def _market_request(path, params, body=None, *, paper=False):
    """Compatibility wrapper for existing synchronous callers."""
    return _lane(path).run(_market_request_in_pool(path, params, body, paper=paper))


def _symbols(tickers):
    result = tuple(dict.fromkeys(ticker.strip().upper() for ticker in tickers))
    if not result or any(not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,15}", ticker) for ticker in result):
        raise ValueError("Supply one or more US stock symbols.")
    return result


async def snapshots_async(tickers, *, batch_size=MAX_BATCH_SIZE, concurrency=4):
    """Fetch normalized Level 1 snapshots in Webull-supported symbol batches."""
    symbols = _symbols(tickers)
    if not 1 <= batch_size <= MAX_BATCH_SIZE or concurrency < 1:
        raise ValueError("Invalid batching limits.")
    semaphore = asyncio.Semaphore(concurrency)

    async def fetch(batch):
        async with semaphore:
            rows = await market_request_async(SNAPSHOTS, {"category": "US_STOCK", "symbols": ",".join(batch)})
        received = int(time.time() * 1000)  # stamped at actual receipt of this batch, not before the request
        return {ticker: normalize_snapshot(rows, ticker, received) for ticker in batch}

    groups = [symbols[index:index + batch_size] for index in range(0, len(symbols), batch_size)]
    merged = {}
    for result in await asyncio.gather(*(fetch(group) for group in groups)):
        merged.update(result)
    return {ticker: merged[ticker] for ticker in symbols}


def snapshots(tickers, *, batch_size=MAX_BATCH_SIZE, concurrency=4):
    return _http_pool.run(snapshots_async(tickers, batch_size=batch_size, concurrency=concurrency))


class _SnapshotBatcher:
    """Coalesce concurrent single-symbol feed polls into one REST snapshot batch."""

    def __init__(self):
        self.pending = {}
        self.flush_task = None

    async def get(self, ticker):
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self.pending.setdefault(ticker, []).append(future)
        if self.flush_task is None:
            self.flush_task = loop.create_task(self.flush())
        return await future

    async def flush(self):
        await asyncio.sleep(0.002)
        pending, self.pending = self.pending, {}
        self.flush_task = None
        try:
            quotes = await snapshots_async(tuple(pending))
        except BaseException as error:
            for futures in pending.values():
                for future in futures:
                    if not future.done():
                        future.set_exception(error)
            return
        for ticker, futures in pending.items():
            for future in futures:
                if not future.done():
                    future.set_result(quotes[ticker])


_snapshot_batchers = WeakKeyDictionary()
_snapshot_batchers_lock = RLock()


def _snapshot_batcher():
    loop = asyncio.get_running_loop()
    with _snapshot_batchers_lock:
        return _snapshot_batchers.setdefault(loop, _SnapshotBatcher())


def snapshot(ticker):
    ticker = _symbols((ticker,))[0]
    return snapshots((ticker,))[ticker]


async def snapshot_async(ticker):
    ticker = _symbols((ticker,))[0]
    return await _snapshot_batcher().get(ticker)


def stock_minutes(ticker, session, count=1200, *, paper=False):
    body = json.dumps({"symbols": [ticker], "category": "US_STOCK", "timespan": "M1",
                       "count": count, "real_time_required": True, "trading_sessions": session},
                      separators=(",", ":")).encode()
    groups = _market_request(BARS, {}, body, paper=paper)
    if isinstance(groups, dict):
        groups = groups.get("result")
    if not isinstance(groups, list):
        raise WebullError("invalid")
    for group in groups:
        if isinstance(group, dict) and group.get("symbol") == ticker:
            rows = group.get("result")
            if isinstance(rows, list) and rows:
                return rows
    raise WebullError("empty")


def normalize_stream_message(row, recv_ts_ms=None):
    """Normalize a decoded MQTT QUOTE/SNAPSHOT/TICK merge into the L1 contract."""
    if not isinstance(row, dict):
        raise WebullError("invalid")
    basic = row.get("basic") if isinstance(row.get("basic"), dict) else {}
    ticker = row.get("symbol") or basic.get("symbol") or row.get("id")
    if not ticker:
        raise WebullError("invalid")
    merged = dict(row)
    merged["symbol"] = ticker
    if "price" not in merged and "last" in merged:
        merged["price"] = merged["last"]
    if "last_trade_time" not in merged:
        merged["last_trade_time"] = merged.get("trade_time") or merged.get("time") or basic.get("timestamp")
    asks, bids = merged.get("asks") or (), merged.get("bids") or ()
    if asks and isinstance(asks[0], dict):
        merged.setdefault("ask", asks[0].get("price"))
        merged.setdefault("ask_size", asks[0].get("size"))
    if bids and isinstance(bids[0], dict):
        merged.setdefault("bid", bids[0].get("price"))
        merged.setdefault("bid_size", bids[0].get("size"))
    return normalize_snapshot([merged], ticker, recv_ts_ms)


class WebullStreamAdapter:
    """Reconnectable Webull stream with heartbeat checks and REST fallback."""

    def __init__(self, transport: StreamTransport, *, heartbeat_seconds=20.0, stale_after=45.0,
                 max_backoff=30.0, clock=time.monotonic, sleep=asyncio.sleep,
                 fallback=snapshots_async):
        if heartbeat_seconds <= 0 or stale_after < heartbeat_seconds or max_backoff <= 0:
            raise ValueError("Invalid streaming timing configuration.")
        self.transport = transport
        self.heartbeat_seconds = heartbeat_seconds
        self.stale_after = stale_after
        self.max_backoff = max_backoff
        self.clock = clock
        self.sleep = sleep
        self.fallback = fallback
        self.symbols = set()
        self.connected = False
        self.mode = "disconnected"
        self.last_message_at = None

    async def subscribe(self, symbol):
        ticker = _symbols((symbol,))[0]
        added = ticker not in self.symbols
        self.symbols.add(ticker)
        if added and self.connected:
            try:
                await self.transport.subscribe((ticker,))
            except Exception:
                # Broken socket: run() sees connected=False, reconnects and resubscribes every symbol.
                self.connected = False

    async def unsubscribe(self, symbol):
        ticker = _symbols((symbol,))[0]
        removed = ticker in self.symbols
        self.symbols.discard(ticker)
        if removed and self.connected:
            try:
                await self.transport.unsubscribe((ticker,))
            except Exception:
                self.connected = False   # reconnect subscribes only the remaining symbols

    async def _fallback(self, on_quote):
        if not self.symbols:
            return
        self.mode = "polling"
        try:
            quotes = await self.fallback(tuple(sorted(self.symbols)))
        except (WebullError, OSError):
            return
        for quote in quotes.values():
            await on_quote(quote)

    async def run(self, on_quote: Callable[[dict], Awaitable[None]]):
        try:
            await self._run(on_quote)
        finally:
            # Cancelled or failed: nobody serves the stream now, so shared feeds must stop reporting it live.
            self.connected = False
            self.mode = "disconnected"

    async def _run(self, on_quote):
        backoff = 1.0
        while True:
            try:
                await self.transport.connect()
                self.connected = True
                self.mode = "streaming"
                self.last_message_at = self.clock()
                if self.symbols:
                    await self.transport.subscribe(tuple(sorted(self.symbols)))
                backoff = 1.0
                while True:
                    try:
                        raw = await self.transport.receive(self.heartbeat_seconds)
                    except TimeoutError:
                        if self.clock() - self.last_message_at >= self.stale_after:
                            raise StreamUnavailable("Webull stream heartbeat is stale.")
                        if not self.connected:
                            raise StreamUnavailable("Stream subscription failed; reconnecting.")
                        continue
                    # Keep the transport's own receipt stamp (taken when the frame arrived) when it has one.
                    stamped = raw.get("recv_ts_ms") if isinstance(raw, dict) else None
                    received = int(stamped) if valid_ms(stamped) else int(time.time() * 1000)
                    quote = normalize_stream_message(raw, received)
                    self.last_message_at = self.clock()
                    self.mode = "streaming"
                    await on_quote(quote)
                    if not self.connected:
                        raise StreamUnavailable("Stream subscription failed; reconnecting.")
            except asyncio.CancelledError:
                raise
            except Exception:
                self.connected = False
                await self._fallback(on_quote)
                await self.sleep(backoff)
                backoff = min(self.max_backoff, backoff * 2)
            finally:
                if self.connected:
                    self.connected = False
                try:
                    await self.transport.disconnect()
                except Exception:
                    pass


def check_paper(symbol="SPY"):
    """Return only sanitized sandbox results. No identifiers, trading calls or storage."""
    def accounts():
        rows = _market_request("/trading/accounts/list", {}, paper=True)
        if not isinstance(rows, list) or not all(isinstance(r, dict) and r.get("account_id") for r in rows):
            raise WebullError("invalid")
        return {"count": len(rows)}

    def bars():
        rows = stock_minutes(symbol, "RTH", 5, paper=True)
        try:
            latest = max(datetime.fromisoformat(row["time"]) for row in rows)
        except (KeyError, TypeError, ValueError):
            raise WebullError("invalid") from None
        return {"count": len(rows), "latest": latest.isoformat(), "symbol": symbol}

    result = {}
    for name, probe in (("accounts", accounts), ("bars", bars)):
        try:
            result[name] = {"status": "ok", **probe()}
        except WebullError as error:
            result[name] = {"status": error.status, "http": error.http_status}
    result["checked_at"] = datetime.now(UTC).isoformat()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ticker", nargs="?", default="SPY")
    parser.add_argument("--record", action="store_true", help="Also save this observation to SQLite")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--paper-check", action="store_true", help="Check sandbox accounts and minute bars, read only")
    args = parser.parse_args()
    if args.paper_check:
        print(json.dumps(check_paper()))
        return
    try:
        message = snapshot(args.ticker.strip().upper())
        received = datetime.now(UTC)
    except (WebullError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps({**message, "trade_utc": datetime.fromtimestamp(message["time"] / 1000, UTC).isoformat(),
                      "received_utc": received.isoformat()}))
    if args.record:
        initialize_database(args.db)
        row = record_observation(args.db, message, received)
        print(f"Stored observation {row}." if row else "Unchanged snapshot already recorded.")


if __name__ == "__main__":
    main()
