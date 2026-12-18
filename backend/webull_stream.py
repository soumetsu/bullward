"""Async StreamTransport backed by Webull's synchronous OpenAPI SDK.

The SDK owns a blocking paho MQTT loop.  This module confines that loop to a
daemon worker thread and publishes decoded, merged Level 1 messages onto the
caller's asyncio loop.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from math import isfinite
import re
from threading import Event, Lock, Thread
import time
from typing import Any, Callable
from uuid import uuid4

from .settings import setting
from .webull_token import configure_sdk_token_dir, load_verified_sdk_token


_SYMBOL = re.compile(r"[A-Z][A-Z0-9.\-]{0,15}")
_REQUIRED_L1 = ("bid", "ask", "bid_size", "ask_size", "last", "quote_time_ms")
log = logging.getLogger("bullward.webull_stream")


class WebullStreamError(RuntimeError):
    """A sanitized streaming connection, subscription, or shutdown failure."""


@dataclass(frozen=True)
class _Failure:
    message: str


def _value(source: Any, *names: str) -> Any:
    if isinstance(source, dict):
        for name in names:
            if name in source:
                return source[name]
        return None
    for name in names:
        if hasattr(source, name):
            return getattr(source, name)
    return None


def _number(value: Any, *, integer: bool = False) -> int | float | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not isfinite(number) or number < 0:
        return None
    return int(number) if integer else number


def _millis(value: Any) -> int | None:
    number = _number(value, integer=True)
    if number is None or number <= 0:
        return None
    # The protobuf currently carries epoch milliseconds.  Accept seconds as a
    # defensive compatibility measure for fake transports and future SDKs.
    return number * 1000 if number < 100_000_000_000 else number


def _symbol(payload: Any) -> str | None:
    basic = _value(payload, "basic")
    ticker = _value(payload, "symbol") or _value(basic, "symbol")
    if not isinstance(ticker, str):
        return None
    ticker = ticker.strip().upper()
    return ticker if _SYMBOL.fullmatch(ticker) else None


def _top(levels: Any) -> tuple[float | None, int | None]:
    try:
        level = levels[0]
    except (IndexError, KeyError, TypeError):
        return None, None
    return _number(_value(level, "price")), _number(_value(level, "size"), integer=True)


def _merge_sdk_message(topic: str, payload: Any, state: dict[str, Any], recv_ts_ms: int) -> dict | None:
    """Merge one decoded QUOTE/SNAPSHOT/TICK packet into a complete L1 row."""
    ticker = _symbol(payload)
    if ticker is None:
        return None
    row = state.setdefault(ticker, {key: None for key in _REQUIRED_L1})
    basic = _value(payload, "basic")
    basic_time = _millis(_value(basic, "timestamp"))
    kind = str(topic).lower()

    if kind == "quote":
        ask, ask_size = _top(_value(payload, "asks"))
        bid, bid_size = _top(_value(payload, "bids"))
        if ask is not None and ask > 0:
            row["ask"] = ask
        if bid is not None and bid > 0:
            row["bid"] = bid
        if ask_size is not None:
            row["ask_size"] = ask_size
        if bid_size is not None:
            row["bid_size"] = bid_size
        if basic_time is not None:
            row["quote_time_ms"] = basic_time
    elif kind == "snapshot":
        last = _number(_value(payload, "price", "last"))
        trade_time = _millis(_value(payload, "last_trade_time", "trade_time")) or basic_time
        volume = _number(_value(payload, "volume", "day_volume"), integer=True)
        if last is not None and last > 0:
            row["last"] = last
        if trade_time is not None:
            row["last_time_ms"] = trade_time
        if volume is not None:
            row["day_volume"] = volume
    elif kind == "tick":
        last = _number(_value(payload, "price", "last"))
        trade_time = _millis(_value(payload, "time", "trade_time")) or basic_time
        if last is not None and last > 0:
            row["last"] = last
        if trade_time is not None:
            row["last_time_ms"] = trade_time
    else:
        return None

    if any(row.get(key) is None for key in _REQUIRED_L1):
        return None
    result = {
        "symbol": ticker,
        "bid": row["bid"],
        "ask": row["ask"],
        "bid_size": row["bid_size"],
        "ask_size": row["ask_size"],
        "last": row["last"],
        "quote_time_ms": row["quote_time_ms"],
        "recv_ts_ms": recv_ts_ms,
        # Compatibility aliases consumed by webull.normalize_stream_message.
        "id": ticker,
        "price": row["last"],
        "time": row.get("last_time_ms") or row["quote_time_ms"],
        "kind": "stock_stream",
    }
    if "day_volume" in row:
        result["day_volume"] = row["day_volume"]
        result["volume"] = row["day_volume"]
    return result


def _symbols(symbols: tuple[str, ...]) -> tuple[str, ...]:
    normalized = tuple(dict.fromkeys(str(symbol).strip().upper() for symbol in symbols))
    if any(not _SYMBOL.fullmatch(symbol) for symbol in normalized):
        raise ValueError("Supply valid US stock symbols.")
    return normalized


class WebullSDKStreamTransport:
    """Concrete async transport for Webull OpenAPI QUOTE/SNAPSHOT/TICK data."""

    def __init__(
        self,
        app_key: str,
        app_secret: str,
        *,
        client_factory: Callable[..., Any],
        category: str = "US_STOCK",
        sub_types: tuple[str, ...] = ("QUOTE", "SNAPSHOT", "TICK"),
        region: str = "us",
        retry_policy: Any = None,
        access_token: str | None = None,
        mqtt_port: int = 1883,
        mqtt_transport: str = "tcp",
        connect_timeout: float = 25.0,
        queue_size: int = 4096,
    ):
        if not app_key or not app_secret:
            raise ValueError("Webull production credentials are required.")
        if connect_timeout <= 0 or queue_size < 1:
            raise ValueError("Invalid Webull stream limits.")
        self._app_key = app_key
        self._app_secret = app_secret
        self._client_factory = client_factory
        self._category = category
        self._sub_types = tuple(sub_types)
        self._region = region
        self._retry_policy = retry_policy
        self._access_token = access_token
        self._mqtt_port = mqtt_port
        self._mqtt_transport = mqtt_transport
        self._connect_timeout = connect_timeout
        self._queue_size = queue_size

        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue | None = None
        self._connect_signal = Event()
        self._connect_failure: str | None = None
        self._client: Any = None
        self._thread: Thread | None = None
        self._stopping = Event()
        self._worker_stopped = Event()
        self._state_lock = Lock()
        self._state: dict[str, dict[str, Any]] = {}

    @property
    def worker_alive(self) -> bool:
        """Expose worker liveness for diagnostics and deterministic tests."""
        return bool(self._thread and self._thread.is_alive())

    def _put(self, item: dict | _Failure) -> None:
        queue = self._queue
        if queue is None:
            return
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            pass

    def _enqueue(self, item: dict | _Failure) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._put, item)
        except RuntimeError:
            pass

    def _signal_connect(self, message: str | None = None) -> None:
        self._connect_failure = message
        self._connect_signal.set()

    def _on_connect(self, client: Any, api_client: Any, session_id: str) -> None:
        del client, api_client, session_id
        self._signal_connect()

    def _on_disconnect(self, client: Any, userdata: Any, return_code: int) -> None:
        del client, userdata
        if return_code and not self._stopping.is_set():
            self._enqueue(_Failure("Webull stream disconnected."))

    def _on_message(self, client: Any, topic: str, payload: Any) -> None:
        del client
        received = time.time_ns() // 1_000_000
        try:
            with self._state_lock:
                message = _merge_sdk_message(topic, payload, self._state, received)
        except Exception:
            # A malformed vendor packet should not terminate paho's callback loop.
            return
        if message is not None:
            self._enqueue(message)

    def _run(self) -> None:
        try:
            self._client.connect_and_loop_forever(logger_enable=False)
        except BaseException:
            if not self._stopping.is_set():
                message = "Webull stream connection failed."
                self._signal_connect(message)
                self._enqueue(_Failure(message))
        else:
            if not self._stopping.is_set():
                message = "Webull stream connection ended."
                self._signal_connect(message)
                self._enqueue(_Failure(message))
        finally:
            self._worker_stopped.set()

    async def _call_sdk(self, method: Callable[..., Any], *args: Any) -> Any:
        """Run one finite SDK HTTP/control call without a persistent executor."""
        done = Event()
        outcome: dict[str, Any] = {}

        def call() -> None:
            try:
                outcome["result"] = method(*args)
            except BaseException:
                outcome["failed"] = True
            finally:
                done.set()

        Thread(target=call, name="webull-sdk-control", daemon=True).start()
        while not done.is_set():
            await asyncio.sleep(0.01)
        if outcome.get("failed"):
            raise WebullStreamError("SDK call failed.")
        return outcome.get("result")

    async def connect(self) -> None:
        if self.worker_alive:
            return
        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue(maxsize=self._queue_size)
        self._connect_signal.clear()
        self._connect_failure = None
        self._stopping.clear()
        self._worker_stopped.clear()
        with self._state_lock:
            self._state.clear()
        kwargs = {
            "mqtt_port": self._mqtt_port,
            "transport": self._mqtt_transport,
        }
        if self._retry_policy is not None:
            kwargs["retry_policy"] = self._retry_policy
        try:
            self._client = self._client_factory(
                self._app_key,
                self._app_secret,
                self._region,
                uuid4().hex,
                **kwargs,
            )
            if self._access_token is not None:
                # The vendor's default _init_client() always calls
                # /auth/tokens/create (and then possibly /check). The only
                # allowed creator in Bullward is scripts.verify_webull, so a
                # verified local token is injected and that initializer is
                # bypassed before the SDK worker thread can run it.
                api_client = getattr(self._client, "api_client", None)
                setter = getattr(api_client, "set_token", None)
                if not callable(setter) or not hasattr(self._client, "_init_client"):
                    raise WebullStreamError("Webull SDK token injection is unavailable; stream not started.")
                setter(self._access_token)
                self._client._init_client = lambda: None
            self._client.on_connect_success = self._on_connect
            self._client.on_quotes_message = self._on_message
            self._client.on_disconnect = self._on_disconnect
            self._thread = Thread(target=self._run, name="webull-sdk-stream", daemon=True)
            self._thread.start()
            deadline = time.monotonic() + self._connect_timeout
            while not self._connect_signal.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            if not self._connect_signal.is_set():
                raise TimeoutError
            if self._connect_failure:
                raise WebullStreamError(self._connect_failure)
        except TimeoutError:
            await self.disconnect()
            raise WebullStreamError("Webull stream connection timed out.") from None
        except asyncio.CancelledError:
            await self.disconnect()
            raise
        except WebullStreamError:
            await self.disconnect()
            raise
        except Exception:
            await self.disconnect()
            raise WebullStreamError("Webull stream could not start.") from None

    async def disconnect(self) -> None:
        self._stopping.set()
        client, thread = self._client, self._thread
        if client is not None:
            # Paho disconnect wakes loop_forever; the private terminate flag also
            # prevents the SDK's outer retry loop from starting another socket.
            try:
                client._thread_terminate = True
            except Exception:
                pass
            try:
                client.disconnect()
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            deadline = time.monotonic() + 3.0
            while thread.is_alive() and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
        self._client = None
        self._thread = None
        self._connect_signal.clear()
        self._connect_failure = None
        self._queue = None
        with self._state_lock:
            self._state.clear()

    async def subscribe(self, symbols: tuple[str, ...]) -> None:
        tickers = _symbols(symbols)
        if not tickers:
            return
        client = self._client
        if client is None or not self.worker_alive:
            raise WebullStreamError("Webull stream is not connected.")
        try:
            # This performs Webull's required signed HTTP subscription step.
            await self._call_sdk(client.subscribe, list(tickers), self._category, list(self._sub_types))
        except Exception:
            raise WebullStreamError("Webull stream subscription was rejected.") from None

    async def unsubscribe(self, symbols: tuple[str, ...]) -> None:
        tickers = _symbols(symbols)
        if not tickers or self._client is None:
            return
        try:
            await self._call_sdk(
                self._client.unsubscribe,
                list(tickers),
                self._category,
                list(self._sub_types),
            )
        except Exception:
            raise WebullStreamError("Webull stream unsubscribe failed.") from None
        with self._state_lock:
            for ticker in tickers:
                self._state.pop(ticker, None)

    async def receive(self, timeout: float) -> dict:
        if timeout <= 0:
            raise ValueError("Receive timeout must be positive.")
        queue = self._queue
        if queue is None:
            raise WebullStreamError("Webull stream is not connected.")
        item = await asyncio.wait_for(queue.get(), timeout)
        if isinstance(item, _Failure):
            raise WebullStreamError(item.message)
        return item


def _load_sdk() -> tuple[Callable[..., Any], str, tuple[str, ...], str, Any]:
    from webull.core.common.region import Region
    from webull.core.retry.retry_policy import NO_RETRY_POLICY
    from webull.data.common.category import Category
    from webull.data.common.subscribe_type import SubscribeType
    from webull.data.data_streaming_client import DataStreamingClient

    return (
        DataStreamingClient,
        Category.US_STOCK.name,
        (SubscribeType.QUOTE.name, SubscribeType.SNAPSHOT.name, SubscribeType.TICK.name),
        Region.US.value,
        NO_RETRY_POLICY,
    )


def make_transport() -> WebullSDKStreamTransport | None:
    """Build the production read-only stream, or return None when unavailable."""
    app_key = setting("WEBULL_API_KEY")
    app_secret = setting("WEBULL_API_SECRET")
    if not app_key or not app_secret:
        return None
    configure_sdk_token_dir()
    access_token = load_verified_sdk_token()
    if access_token is None:
        message = ("Webull stream refused: no checkout-local verified SDK token. "
                   "Run `python -m scripts.verify_webull` intentionally to trigger phone approval.")
        log.warning(message)
        raise WebullStreamError(message)
    try:
        factory, category, sub_types, region, retry_policy = _load_sdk()
    except (ImportError, AttributeError):
        return None
    return WebullSDKStreamTransport(
        app_key,
        app_secret,
        client_factory=factory,
        category=category,
        sub_types=sub_types,
        region=region,
        retry_policy=retry_policy,
        access_token=access_token,
    )
