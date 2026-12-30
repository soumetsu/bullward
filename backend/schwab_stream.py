"""Schwab Streamer (WebSocket) client for real-time Level One equities and options.

Tier 1 safe: no LLM calls, no screenshots, no SQLite. Pure Python state machine around one WebSocket.

Protocol (Schwab Trader API Streamer)
  1. GET /trader/v1/userPreference -> streamerInfo[0]: streamerSocketUrl, schwabClientCustomerId,
     schwabClientCorrelId, schwabClientChannel, schwabClientFunctionId (fetched by schwab.SchwabClient).
  2. Open the WebSocket and send ADMIN/LOGIN with the OAuth access token in parameters.Authorization.
  3. SUBS (replace), ADD (append) and UNSUBS for LEVELONE_EQUITIES / LEVELONE_OPTIONS with numeric fields.
  4. Frames: {"response": [...]} acknowledges a request id with content.code (0 = success);
     {"notify": [{"heartbeat": ms}]} keeps the session alive; {"data": [...]} carries quotes.
     Level One delivery is "change": each item only has the fields that changed, keyed by number, so
     items are merged into per-symbol state before normalization.

The access token lives 30 minutes. Before it expires the transport re-logs in on a fresh socket with a
refreshed token (single-flight in SchwabClient) and resubscribes, so callers see one continuous stream.

SchwabStreamTransport implements webull.StreamTransport (connect/disconnect/subscribe/unsubscribe/
receive(timeout) -> dict) so webull.WebullStreamAdapter and live_feed.LiveFeed can drive it. Emitted
dicts carry the repo Level 1 shape (symbol, bid, ask, bid_size, ask_size, last, quote_time_ms,
recv_ts_ms) plus trade_time for the adapter's normalizer.

Unauthorized degrade: when Schwab is unconfigured or needs a browser login, connect() raises
LoginRequired without any network call, and status() reports state="login_required". Tokens are never
logged, never put in exceptions and never appear in status payloads.

The `websockets` package is imported lazily; without it connect() raises StreamUnavailable("websockets
not installed") and nothing else breaks.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import time
from typing import Any, Awaitable, Callable, Protocol

from . import schwab
from .schwab import L1_KEYS, SchwabClient, SchwabError, compact_symbol, to_schwab_symbol, _OSI, _num, _ms
from .webull import StreamUnavailable

log = logging.getLogger("bullward.schwab_stream")

EQUITIES = "LEVELONE_EQUITIES"
OPTIONS = "LEVELONE_OPTIONS"
FUTURES = "LEVELONE_FUTURES"
FOREX = "LEVELONE_FOREX"

# Field numbers from the Schwab Streamer guide (also in schwab-py's LevelOneEquityFields / LevelOneOptionFields).
EQUITY_FIELDS = {
    "symbol": 0, "bid": 1, "ask": 2, "last": 3, "bid_size": 4, "ask_size": 5, "volume": 8, "last_size": 9,
    "high": 10, "low": 11, "close": 12, "open": 17, "net_change": 18, "security_status": 32, "mark": 33,
    "quote_time_ms": 34, "trade_time_ms": 35, "bid_time_ms": 37, "ask_time_ms": 38,
}
OPTION_FIELDS = {
    "symbol": 0, "bid": 2, "ask": 3, "last": 4, "high": 5, "low": 6, "close": 7, "volume": 8,
    "open_interest": 9, "volatility": 10, "open": 15, "bid_size": 16, "ask_size": 17, "last_size": 18,
    "net_change": 19, "strike": 20, "contract_type": 21, "underlying": 22, "days_to_expiration": 27,
    "delta": 28, "gamma": 29, "theta": 30, "vega": 31, "rho": 32, "security_status": 33,
    "underlying_price": 35, "mark": 37, "quote_time_ms": 38, "trade_time_ms": 39,
}
FUTURES_FIELDS = {
    "symbol": 0, "bid": 1, "ask": 2, "last": 3, "bid_size": 4, "ask_size": 5, "volume": 8, "last_size": 9,
    "quote_time_ms": 10, "trade_time_ms": 11, "high": 12, "low": 13, "close": 14, "open": 18, "net_change": 19,
    "open_interest": 23, "mark": 24, "tick_size": 25, "tick_amount": 26, "multiplier": 31,
}
FOREX_FIELDS = {
    "symbol": 0, "bid": 1, "ask": 2, "last": 3, "bid_size": 4, "ask_size": 5, "volume": 6, "last_size": 7,
    "quote_time_ms": 8, "trade_time_ms": 9, "high": 10, "low": 11, "close": 12, "open": 15, "net_change": 16,
    "mark": 29,
}
FIELD_MAPS = {EQUITIES: EQUITY_FIELDS, OPTIONS: OPTION_FIELDS, FUTURES: FUTURES_FIELDS, FOREX: FOREX_FIELDS}
# Size units, verified live on 2026-12-16 (AAPL and SPY, stream and REST side by side with Webull): equity
# bid_size/ask_size are SHARES, not round lots of 100 (values 40-600 in multiples of the 40-share round lot that
# applies to $250-$1,000 stocks, equal to Webull's size at the same price). Option sizes are contracts. No scaling.
SIZE_UNIT = "shares"
_TEXT_FIELDS = {"symbol", "security_status", "contract_type", "underlying"}
_INT_FIELDS = {"bid_size", "ask_size", "volume", "last_size", "open_interest", "days_to_expiration"}

# Response codes (Schwab Streamer guide).
CODE_SUCCESS = 0
CODE_LOGIN_DENIED = 3
CODE_CLOSE_CONNECTION = 12
CODE_STOP_STREAMING = 30
_RECONNECT_CODES = {CODE_CLOSE_CONNECTION, 20, CODE_STOP_STREAMING}  # 20 = stream connection not found

SESSION_MAX = 1800.0       # an access token (and so a streamer login) lives 30 minutes
SESSION_MARGIN = 120.0     # rotate the login this long before the token would expire
MAX_STATE_SYMBOLS = 2000


class LoginRequired(StreamUnavailable):
    """Schwab is unconfigured or needs a browser login. No network was attempted."""


class WebSocketLike(Protocol):
    async def send(self, message: str) -> None: ...
    async def recv(self) -> str | bytes: ...
    async def close(self) -> None: ...


Connector = Callable[[str], Awaitable[WebSocketLike]]


async def websockets_connect(url: str) -> WebSocketLike:
    """Default connector. websockets is optional so the rest of the app imports without it."""
    try:
        import websockets  # noqa: PLC0415  (optional dependency)
    except ImportError:
        raise StreamUnavailable("Schwab streaming needs the websockets package.") from None
    if not url.startswith("wss://"):
        raise StreamUnavailable("Schwab streamer URL must use wss://.")
    return await websockets.connect(url, open_timeout=10, close_timeout=3, ping_interval=20,
                                    ping_timeout=20, max_size=4 * 1024 * 1024)


def is_option(symbol: str) -> bool:
    return bool(_OSI.fullmatch(symbol.strip().upper()))


def _clean(symbols) -> tuple[str, ...]:
    if isinstance(symbols, str):
        symbols = (symbols,)
    out = []
    for raw in symbols:
        text = str(raw).strip().upper()
        if not text:
            continue
        out.append(compact_symbol(text) if is_option(text) else text)
    return tuple(dict.fromkeys(out))


def decode_fields(service: str, item: dict) -> dict:
    """Numeric Schwab keys -> named fields. Only fields present in the item are returned (delta update)."""
    fields = FIELD_MAPS[service]
    out: dict[str, Any] = {}
    for name, number in fields.items():
        if name == "symbol":
            continue
        raw = item.get(str(number))
        if raw is None:
            continue
        if name in _TEXT_FIELDS:
            out[name] = str(raw)
        elif name.endswith("_ms"):
            value = _ms(raw)
            if value is not None:
                out[name] = value
        else:
            value = _num(raw)
            if value is None:
                continue
            out[name] = int(value) if name in _INT_FIELDS else value
    if "delayed" in item:
        out["delayed"] = bool(item["delayed"])
    if item.get("assetMainType"):
        out["asset_type"] = str(item["assetMainType"])
    return out


def normalize_state(symbol: str, service: str, state: dict, recv_ts_ms: int) -> dict:
    """Merged per-symbol state -> repo Level 1 shape (plus extras). Pure."""
    quote = {key: state.get(key) for key in L1_KEYS}
    quote.update(symbol=symbol, recv_ts_ms=recv_ts_ms, source="Schwab",
                 asset_type=state.get("asset_type") or ("OPTION" if service == OPTIONS else "EQUITY"),
                 delayed=bool(state.get("delayed", False)), mark=state.get("mark"),
                 volume=state.get("volume"), trade_time_ms=state.get("trade_time_ms"),
                 kind="option_stream" if service == OPTIONS else "stock_stream")
    quote_time = state.get("quote_time_ms")
    quote["quote_age_ms"] = recv_ts_ms - quote_time if quote_time else None
    # webull.normalize_stream_message reads trade_time / time.
    quote["trade_time"] = state.get("trade_time_ms")
    if service == OPTIONS:
        iv = state.get("volatility")
        quote.update(delta=state.get("delta"), gamma=state.get("gamma"), theta=state.get("theta"),
                     vega=state.get("vega"), rho=state.get("rho"),
                     imp_vol=round(iv / 100, 6) if iv is not None else None,  # Schwab reports percent
                     open_interest=state.get("open_interest"), underlying=state.get("underlying"),
                     underlying_price=state.get("underlying_price"),
                     days_to_expiration=state.get("days_to_expiration"))
    return quote


def tradable(quote: dict) -> bool:
    """Enough fields for webull.normalize_snapshot: positive last and a trade time in ms."""
    last, trade = quote.get("last"), quote.get("trade_time")
    if any(quote.get(side) is not None and quote[side] <= 0 for side in ("bid", "ask")):
        return False  # normalize_snapshot rejects non-positive bid/ask
    return isinstance(last, (int, float)) and last > 0 and isinstance(trade, int) and trade >= 1_000_000_000_000


class SchwabStreamTransport:
    """webull.StreamTransport over the Schwab Streamer. One socket, one login, merged Level One state."""

    def __init__(self, client: SchwabClient | None = None, *, connector: Connector = websockets_connect,
                 clock=time.monotonic, wall_ms=lambda: int(time.time() * 1000),
                 stale_after: float = 60.0, login_timeout: float = 10.0,
                 equity_fields: dict[str, int] | None = None, option_fields: dict[str, int] | None = None,
                 emit_incomplete: bool = False):
        self._client = client
        self.connector = connector
        self.clock = clock
        self.wall_ms = wall_ms
        self.stale_after = stale_after
        self.login_timeout = login_timeout
        self.emit_incomplete = emit_incomplete
        self.fields = {EQUITIES: sorted((equity_fields or EQUITY_FIELDS).values()),
                       OPTIONS: sorted((option_fields or OPTION_FIELDS).values())}
        self.ws: WebSocketLike | None = None
        self.info: dict | None = None
        self.state = "disconnected"
        self.last_error: str | None = None
        self.wanted: dict[str, set[str]] = {EQUITIES: set(), OPTIONS: set()}   # repo symbols
        self.active: dict[str, set[str]] = {EQUITIES: set(), OPTIONS: set()}   # live on this socket
        self.quotes: dict[str, dict] = {}       # merged per-symbol state
        self.services: dict[str, str] = {}
        self.pending: dict[str, str] = {}       # requestid -> command
        self._queue: collections.deque[dict] = collections.deque()
        self._request_id = 0
        self.last_frame_at: float | None = None
        self.last_heartbeat_ms: int | None = None
        self.session_deadline: float | None = None
        self.logins = 0

    @property
    def client(self) -> SchwabClient:
        return self._client or schwab.get_client()

    # ----- status

    def status(self) -> dict:
        """Safe for JSON responses: no tokens, ids or URLs."""
        now = self.clock()
        return {
            "state": self.state, "login_required": self.state == "login_required",
            "error": self.last_error, "logins": self.logins,
            "equities": sorted(self.wanted[EQUITIES]), "options": sorted(self.wanted[OPTIONS]),
            "seconds_since_frame": round(now - self.last_frame_at, 3) if self.last_frame_at is not None else None,
            "last_heartbeat_ms": self.last_heartbeat_ms,
            "session_seconds_left": round(self.session_deadline - now, 1) if self.session_deadline else None,
        }

    def snapshot(self, symbol: str) -> dict | None:
        """Latest normalized quote for a symbol, complete or not."""
        key = _clean(symbol)[0] if _clean(symbol) else ""
        state = self.quotes.get(key)
        return normalize_state(key, self.services[key], state, self.wall_ms()) if state else None

    def _fail(self, state: str, message: str) -> None:
        self.state, self.last_error = state, self.client.redact(message)

    # ----- wire

    def _next_id(self) -> str:
        self._request_id += 1
        return str(self._request_id)

    def _request(self, service: str, command: str, parameters: dict) -> dict:
        info = self.info or {}
        request_id = self._next_id()
        self.pending[request_id] = command
        return {"service": service, "requestid": request_id, "command": command,
                "SchwabClientCustomerId": info.get("schwabClientCustomerId", ""),
                "SchwabClientCorrelId": info.get("schwabClientCorrelId", ""), "parameters": parameters}

    async def _send(self, *requests: dict) -> None:
        if self.ws is None:
            raise StreamUnavailable("Schwab stream is not connected.")
        await self.ws.send(json.dumps({"requests": list(requests)}, separators=(",", ":")))

    async def _recv_frame(self, timeout: float) -> dict:
        if self.ws is None:
            raise StreamUnavailable("Schwab stream is not connected.")
        try:
            raw = await asyncio.wait_for(self.ws.recv(), max(0.0, timeout))
        except (TimeoutError, asyncio.CancelledError):
            raise
        except Exception as exc:  # ConnectionClosed and friends
            raise StreamUnavailable(f"Schwab stream closed ({type(exc).__name__}).") from None
        self.last_frame_at = self.clock()
        try:
            frame = json.loads(raw)
        except (TypeError, ValueError):
            log.warning("Schwab stream sent an unreadable frame; ignored.")
            return {}
        return frame if isinstance(frame, dict) else {}

    # ----- StreamTransport

    async def connect(self) -> None:
        await self._close_socket()
        self.state = "connecting"
        client = self.client
        try:
            if client.state() in ("unconfigured", "needs_login", "expired"):
                raise SchwabError("Schwab login required.", 401)
            token = await client.access_token()
            if self.info is None:
                self.info = await client.streamer_info()
        except SchwabError as exc:
            if exc.status == 401 or client.state() in ("unconfigured", "needs_login", "expired"):
                self._fail("login_required", "Schwab login required. Open Schwab login in Settings.")
                raise LoginRequired(self.last_error) from None
            self._fail("error", str(exc))
            raise StreamUnavailable(self.last_error) from None
        try:
            self.ws = await self.connector(self.info["streamerSocketUrl"])
        except StreamUnavailable as exc:
            self._fail("error", str(exc))
            raise
        except Exception as exc:
            self._fail("error", f"Schwab stream connect failed ({type(exc).__name__}).")
            raise StreamUnavailable(self.last_error) from None
        self.last_frame_at = self.clock()
        login = self._request("ADMIN", "LOGIN", {
            "Authorization": token,
            "SchwabClientChannel": self.info.get("schwabClientChannel", ""),
            "SchwabClientFunctionId": self.info.get("schwabClientFunctionId", ""),
        })
        del token
        try:
            await self._send(login)
            await self._await_login(login["requestid"])
        except BaseException:
            await self._close_socket()
            raise
        self.logins += 1
        self.state, self.last_error = "streaming", None
        expires = client.access_expires_at()
        left = (expires - client.clock()) if expires else SESSION_MAX
        self.session_deadline = self.clock() + max(30.0, min(SESSION_MAX, left) - SESSION_MARGIN)
        self.active = {EQUITIES: set(), OPTIONS: set()}
        for service, symbols in self.wanted.items():
            if symbols:
                await self._send(self._subs(service, "SUBS", symbols))
                self.active[service] = set(symbols)

    async def _await_login(self, request_id: str) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.login_timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                self._fail("error", "Schwab stream login timed out.")
                raise StreamUnavailable(self.last_error)
            try:
                frame = await self._recv_frame(remaining)
            except TimeoutError:
                continue
            for item in frame.get("response") or ():
                if not isinstance(item, dict) or str(item.get("requestid")) != request_id:
                    continue
                self.pending.pop(request_id, None)
                code = _code(item)
                if code == CODE_SUCCESS:
                    return
                if code == CODE_LOGIN_DENIED:
                    self.client.invalidate_access()
                    self._fail("login_required" if self.client.state() == "expired" else "error",
                               "Schwab stream login was denied.")
                    raise (LoginRequired if self.state == "login_required" else StreamUnavailable)(self.last_error)
                self._fail("error", f"Schwab stream login failed (code {code}).")
                raise StreamUnavailable(self.last_error)
            self._ingest(frame, responses=False)

    async def disconnect(self) -> None:
        ws, self.ws = self.ws, None
        if ws is not None:
            try:
                await self._send_on(ws, self._request("ADMIN", "LOGOUT", {}))
            except Exception:
                pass
            await _quiet_close(ws)
        self.active = {EQUITIES: set(), OPTIONS: set()}
        self.session_deadline = None
        if self.state not in ("login_required",):
            self.state = "disconnected"

    async def _send_on(self, ws, request):
        await ws.send(json.dumps({"requests": [request]}, separators=(",", ":")))

    async def _close_socket(self) -> None:
        ws, self.ws = self.ws, None
        if ws is not None:
            await _quiet_close(ws)

    def _subs(self, service: str, command: str, symbols) -> dict:
        params = {"keys": ",".join(to_schwab_symbol(s) for s in sorted(symbols))}
        if command != "UNSUBS":
            params["fields"] = ",".join(str(n) for n in self.fields[service])
        return self._request(service, command, params)

    async def subscribe(self, symbols) -> None:
        for service, batch in _split(_clean(symbols)).items():
            self.wanted[service].update(batch)
            if self.ws is None:
                continue
            new = [s for s in batch if s not in self.active[service]]
            if not new:
                continue
            command = "ADD" if self.active[service] else "SUBS"
            await self._send(self._subs(service, command, new))
            self.active[service].update(new)

    async def unsubscribe(self, symbols) -> None:
        for service, batch in _split(_clean(symbols)).items():
            self.wanted[service].difference_update(batch)
            for symbol in batch:
                self.quotes.pop(symbol, None)
                self.services.pop(symbol, None)
            live = [s for s in batch if s in self.active[service]]
            if self.ws is None or not live:
                continue
            await self._send(self._subs(service, "UNSUBS", live))
            self.active[service].difference_update(live)
        self._queue = collections.deque(q for q in self._queue if q["symbol"] in self.services)

    async def receive(self, timeout: float) -> dict:
        """Next normalized quote. TimeoutError when none arrives in time; StreamUnavailable when the
        socket closes, goes silent past stale_after (no data or heartbeat) or Schwab ends the session."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout)  # real time; self.clock drives staleness and session expiry
        while True:
            if self._queue:
                return self._queue.popleft()
            if self.ws is None:
                raise StreamUnavailable("Schwab stream is not connected.")
            if self.session_deadline is not None and self.clock() >= self.session_deadline:
                await self._rotate()
                continue
            if self.last_frame_at is not None and self.clock() - self.last_frame_at >= self.stale_after:
                self._fail("stale", "Schwab stream heartbeat is stale.")
                # Cool Schwab down briefly (data_source "stale") so feeds poll Webull instead of a silent stream.
                from . import data_source
                data_source.get_resolver().note_failure("stale")
                raise StreamUnavailable(self.last_error)
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError
            wait = min(remaining, self.stale_after - (self.clock() - (self.last_frame_at or self.clock())))
            if self.session_deadline is not None:
                wait = min(wait, max(0.0, self.session_deadline - self.clock()))
            try:
                frame = await self._recv_frame(max(0.0, wait))
            except TimeoutError:
                continue
            self._ingest(frame)

    async def _rotate(self) -> None:
        """Access token is about to expire: log in again on a fresh socket and resubscribe."""
        log.info("Schwab stream session rotating before the access token expires.")
        old, self.ws = self.ws, None
        if old is not None:
            await _quiet_close(old)
        await self.connect()

    # ----- frames

    def _ingest(self, frame: dict, *, responses: bool = True) -> None:
        for note in frame.get("notify") or ():
            if isinstance(note, dict) and "heartbeat" in note:
                self.last_heartbeat_ms = _ms(note.get("heartbeat"))
        if responses:
            for item in frame.get("response") or ():
                if isinstance(item, dict):
                    self._on_response(item)
        received = self.wall_ms()
        for block in frame.get("data") or ():
            if not isinstance(block, dict):
                continue
            service = block.get("service")
            if service not in FIELD_MAPS:
                continue
            for item in block.get("content") or ():
                if not isinstance(item, dict) or not item.get("key"):
                    continue
                self._merge(service, item, received)

    def _merge(self, service: str, item: dict, received: int) -> None:
        symbol = compact_symbol(str(item["key"]).upper())
        if symbol not in self.wanted[service]:
            return  # late update after UNSUBS
        state = self.quotes.get(symbol)
        if state is None:
            if len(self.quotes) >= MAX_STATE_SYMBOLS:
                return
            state = self.quotes[symbol] = {}
            self.services[symbol] = service
        state.update(decode_fields(service, item))
        quote = normalize_state(symbol, service, state, received)
        if self.emit_incomplete or tradable(quote):
            # Keep only the latest pending update per symbol so a slow consumer never sees stale backlog.
            self._queue = collections.deque(q for q in self._queue if q["symbol"] != symbol)
            self._queue.append(quote)

    def _on_response(self, item: dict) -> None:
        command = self.pending.pop(str(item.get("requestid")), item.get("command"))
        code = _code(item)
        if code == CODE_SUCCESS:
            return
        if code in _RECONNECT_CODES:
            self._fail("error", f"Schwab ended the stream session (code {code}).")
            raise StreamUnavailable(self.last_error)
        if code == CODE_LOGIN_DENIED:
            self.client.invalidate_access()
            self._fail("error", "Schwab stream login was denied.")
            raise StreamUnavailable(self.last_error)
        self.last_error = f"Schwab {item.get('service', '')} {command} failed (code {code})."
        log.warning("%s", self.last_error)


def _code(item: dict) -> int | None:
    content = item.get("content") if isinstance(item.get("content"), dict) else {}
    try:
        return int(content.get("code"))
    except (TypeError, ValueError):
        return None


def _split(symbols: tuple[str, ...]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for symbol in symbols:
        out.setdefault(OPTIONS if is_option(symbol) else EQUITIES, []).append(symbol)
    return out


async def _quiet_close(ws) -> None:
    try:
        await asyncio.wait_for(ws.close(), 3)
    except Exception:
        pass


# --------------------------------------------------------------------------- standalone runner

class SchwabStreamRunner:
    """Reconnect loop for callers that need options (webull.WebullStreamAdapter only accepts equities).

    Backoff doubles to max_backoff on failures. LoginRequired waits login_retry seconds (no network while
    waiting, because SchwabClient.state() is local) so an unauthorized app never hammers Schwab.
    """

    def __init__(self, transport: SchwabStreamTransport, *, receive_timeout: float = 5.0, max_backoff: float = 30.0,
                 login_retry: float = 60.0, sleep=asyncio.sleep):
        self.transport, self.receive_timeout = transport, receive_timeout
        self.max_backoff, self.login_retry, self.sleep = max_backoff, login_retry, sleep
        self.reconnects = 0

    async def run(self, on_quote: Callable[[dict], Awaitable[None]], *, stop: asyncio.Event | None = None) -> None:
        backoff = 1.0
        while stop is None or not stop.is_set():
            try:
                await self.transport.connect()
                backoff = 1.0
                while stop is None or not stop.is_set():
                    try:
                        quote = await self.transport.receive(self.receive_timeout)
                    except TimeoutError:
                        continue
                    await on_quote(quote)
                return
            except asyncio.CancelledError:
                raise
            except LoginRequired:
                await self.transport.disconnect()
                await self.sleep(self.login_retry)
            except Exception as exc:
                if not isinstance(exc, StreamUnavailable):
                    log.warning("Schwab stream error (%s); reconnecting.", type(exc).__name__)
                await self.transport.disconnect()
                self.reconnects += 1
                await self.sleep(backoff)
                backoff = min(self.max_backoff, backoff * 2)
            finally:
                if stop is not None and stop.is_set():
                    await self.transport.disconnect()


# --------------------------------------------------------------------------- REST comparison / fallback

async def rest_quotes(symbols, client: SchwabClient | None = None) -> dict[str, dict]:
    """REST Level 1 quotes in the same shape as the stream. {} when unauthorized or on any Schwab error,
    so it can be passed as WebullStreamAdapter(fallback=rest_quotes) without crashing the adapter."""
    client = client or schwab.get_client()
    if client.state() not in ("ok", "expiring"):
        return {}
    try:
        return await client.level_one_quotes(list(_clean(symbols)))
    except SchwabError as exc:
        log.warning("Schwab REST quote fallback failed: %s", client.redact(str(exc)))
        return {}


def make_transport() -> SchwabStreamTransport | None:
    """Return a transport for opt-in wiring, or None when Schwab is not configured."""
    from . import schwab
    return SchwabStreamTransport(schwab.get_client()) if schwab.configured() else None
