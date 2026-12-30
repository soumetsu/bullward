"""Charles Schwab Trader API client: OAuth 2.0, token store, market data and order builders.

Tier 1 safe: no LLM calls, no screenshots. All network goes through one pooled httpx2 AsyncClient
per event loop; locks only guard in-memory state and are never held across a network await.

OAuth (authorization-code flow)
  authorize: GET  https://api.schwabapi.com/v1/oauth/authorize?response_type=code&client_id=..&redirect_uri=..&state=..
  token:     POST https://api.schwabapi.com/v1/oauth/token  (HTTP Basic client_id:client_secret, form body)
  The access token lives 30 minutes and is refreshed on demand (single-flight) before expiry. The refresh
  token lives 7 days from the browser login; status reports ok / expiring (<24 h left) / expired.

Credentials come only from the environment or the git-ignored .env via settings.setting():
  SCHWAB_CLIENT_ID, SCHWAB_CLIENT_SECRET, SCHWAB_CALLBACK_URL (default https://127.0.0.1:8182),
  SCHWAB_TOKEN_PATH (default backend/data/schwab-token.json, written atomically with 0600 permissions).
They never appear in status payloads, errors, logs or repr output.

Orders
  Builders are pure functions producing Schwab Trader API JSON for the local preview. This module sends no order:
  its client allows GET on a short list of paths only, and live orders belong to backend/live_execution.py.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time as dtime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2 as httpx  # declared in requirements.txt; same API as httpx

from .settings import ENV_FILE, setting
from .timeframes import EASTERN

log = logging.getLogger("bullward.schwab")

API_BASE = "https://api.schwabapi.com"
AUTHORIZE_URL = API_BASE + "/v1/oauth/authorize"
TOKEN_PATH_URL = "/v1/oauth/token"
CHAINS_PATH = "/marketdata/v1/chains"
EXPIRATIONS_PATH = "/marketdata/v1/expirationchain"
QUOTES_PATH = "/marketdata/v1/quotes"
PRICE_HISTORY_PATH = "/marketdata/v1/pricehistory"
MARKET_HOURS_PATH = "/marketdata/v1/markets/equity"
# pricehistory: frequencyType=minute takes frequency 1, 5, 10, 15 or 30; daily/weekly/monthly take 1.
# Measured live 2026-12-16 (AAPL): 1-minute bars reach back about 48 calendar days, 5/30-minute bars
# about 260 days, daily bars to 1985 (split-adjusted). One request returns the whole available depth;
# a startDate earlier than the depth is silently clamped. The newest candle may still be forming.
PRICE_HISTORY_MINUTES = (1, 5, 10, 15, 30)
PRICE_HISTORY_FREQUENCY_TYPES = ("minute", "daily", "weekly", "monthly")
USER_PREFERENCE_PATH = "/trader/v1/userPreference"
# Every path SchwabClient.request may read. Nothing else is ever asked with it, and nothing is ever written with it.
READ_PATHS = re.compile(r"/marketdata/v1/(?:chains|expirationchain|quotes|pricehistory|markets/(?:equity|future|forex|bond))|/trader/v1/userPreference"
                        r"|/trader/v1/accounts/(?:accountNumbers|(?:[A-Za-z0-9_=-]|%3D)+(?:/orders)?)")
STREAMER_KEYS = ("streamerSocketUrl", "schwabClientCustomerId", "schwabClientCorrelId",
                 "schwabClientChannel", "schwabClientFunctionId")
L1_KEYS = ("symbol", "bid", "ask", "bid_size", "ask_size", "last", "quote_time_ms", "recv_ts_ms")

DEFAULT_CALLBACK = "https://127.0.0.1:8182"
FALLBACK_CALLBACK = "https://127.0.0.1"
DEFAULT_TOKEN_PATH = "backend/data/schwab-token.json"
ACCESS_TTL = 1800.0
REFRESH_TTL = 7 * 86400.0
REFRESH_MARGIN = 300.0  # refresh the access token when fewer than 5 minutes remain
EXPIRING_WINDOW = 86400.0
RATE_LIMIT = 120  # requests per rolling minute (Schwab app limit)
RATE_RESERVE = 64  # left by market data for LIVE orders/account reads (36/min 5s held-lot polls + 28/min liquidate/exit headroom)
RATE_WINDOW = 60.0
RATE_MAX_WAIT = 2.0
TIMEOUT = httpx.Timeout(6.0, connect=3.0)
FLATTEN_0DTE = dtime(15, 30)  # mandatory flatten window opens 15:30 ET for same-day expiries
MAX_QUANTITY = 1000
_SENTINEL_NAN = -999.0

STATES = ("unconfigured", "needs_login", "ok", "expiring", "expired")


class SchwabError(Exception):
    """Sanitized error: message never contains credentials or tokens."""

    def __init__(self, message: str, status: int = 503):
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------------- configuration

def client_id() -> str:
    return setting("SCHWAB_CLIENT_ID")


def _client_secret() -> str:
    return setting("SCHWAB_CLIENT_SECRET")


def configured() -> bool:
    return bool(client_id() and _client_secret())


def callback_url() -> str:
    value = setting("SCHWAB_CALLBACK_URL") or DEFAULT_CALLBACK
    parts = urlsplit(value)
    if parts.scheme != "https" or parts.hostname != "127.0.0.1" or value.endswith("/"):
        # Schwab matches callbacks exactly; fall back to the registered secondary URL.
        return FALLBACK_CALLBACK
    return value


def token_path() -> Path:
    raw = setting("SCHWAB_TOKEN_PATH") or DEFAULT_TOKEN_PATH
    path = Path(raw)
    return path if path.is_absolute() else ENV_FILE.parent / path


def _iso(epoch: float | None) -> str | None:
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z") if epoch else None


# --------------------------------------------------------------------------- token store

def write_token_file(path: Path, data: dict) -> None:
    """Atomic write: 0600 temp file in the same directory, fsync, then os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".schwab-token.", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def read_token_file(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        log.warning("Schwab token file is unreadable; a new login is required.")
        return None
    try:
        if path.stat().st_mode & 0o077:
            os.chmod(path, 0o600)
    except OSError:
        pass
    return data if isinstance(data, dict) else None


# --------------------------------------------------------------------------- rate limiting

class RateLimiter:
    """Rolling-window limiter (120 requests per minute). Waits briefly, otherwise fails fast."""

    def __init__(self, limit: int = RATE_LIMIT, window: float = RATE_WINDOW, clock=time.monotonic):
        self.limit, self.window, self.clock = limit, window, clock
        self.kept = 0       # requests that market data leaves free; the engine of live automation sets it
        self._hits: collections.deque[float] = collections.deque()
        self._lock = threading.Lock()

    def reserve(self, leave: int = 0) -> float:
        """Record a request that leaves this many free, and return 0. Or return the seconds to wait without recording."""
        with self._lock:
            now = self.clock()
            while self._hits and now - self._hits[0] >= self.window:
                self._hits.popleft()
            over = len(self._hits) - (self.limit - leave)
            if over < 0:
                self._hits.append(now)
                return 0.0
            return self.window - (now - self._hits[over])

    @property
    def remaining(self) -> int:
        with self._lock:
            now = self.clock()
            return self.limit - sum(1 for t in self._hits if now - t < self.window)

    async def acquire(self, max_wait: float = RATE_MAX_WAIT, leave: int = 0) -> None:
        while True:
            wait = self.reserve(leave)
            if wait <= 0:
                return
            if wait > max_wait:
                raise SchwabError("Schwab request budget (120/min) is used up. Retry shortly.", 429)
            await asyncio.sleep(wait)


# --------------------------------------------------------------------------- client

class SchwabClient:
    def __init__(self, *, clock=time.time, transport=None, path: Path | None = None):
        self.clock = clock
        self.transport = transport
        self._path = path
        self._lock = threading.Lock()  # guards in-memory state only
        self._token: dict | None = None
        self._loaded = False
        self._invalid = False  # refresh token rejected by Schwab
        self._version = 0  # changes with every saved or reloaded token
        self._inflight: tuple[asyncio.AbstractEventLoop, asyncio.Future] | None = None
        self._pending_states: dict[str, float] = {}
        self._http: httpx.AsyncClient | None = None
        self._http_loop: asyncio.AbstractEventLoop | None = None
        self.limiter = RateLimiter(clock=time.monotonic)
        self._expirations: dict[str, tuple[float, list[str]]] = {}

    def __repr__(self) -> str:
        return f"<SchwabClient state={self.state()}>"

    @property
    def path(self) -> Path:
        return self._path or token_path()

    # ----- secrecy

    def _secrets(self) -> list[str]:
        values = [client_id(), _client_secret()]
        token = self._token or {}
        values += [token.get("access_token") or "", token.get("refresh_token") or "", token.get("id_token") or ""]
        return [v for v in values if v and len(v) >= 4]

    def redact(self, text: str) -> str:
        for value in self._secrets():
            text = text.replace(value, "***")
        return text

    # ----- token state

    def _load(self) -> dict | None:
        with self._lock:
            if not self._loaded:
                self._token = read_token_file(self.path)
                self._loaded = True
            return self._token

    def reload(self) -> None:
        with self._lock:
            self._loaded = False
            self._invalid = False
            self._version += 1

    def _save(self, token: dict) -> None:
        write_token_file(self.path, token)
        with self._lock:
            self._token, self._loaded, self._invalid = token, True, False
            self._version += 1

    def state(self) -> str:
        if not configured():
            return "unconfigured"
        token = self._load()
        if not token or not token.get("refresh_token"):
            return "needs_login"
        left = float(token.get("refresh_expires_at") or 0) - self.clock()
        if self._invalid or left <= 0:
            return "expired"
        return "expiring" if left < EXPIRING_WINDOW else "ok"

    def status(self) -> dict:
        """Shared contract for GET /api/schwab/status. Never contains tokens, client id or secret."""
        state = self.state()
        token = self._load() if state not in ("unconfigured", "needs_login") else None
        refresh_at = float(token["refresh_expires_at"]) if token and token.get("refresh_expires_at") else None
        access_at = float(token["access_expires_at"]) if token and token.get("access_expires_at") else None
        return {
            "configured": state != "unconfigured",
            "authorized": state in ("ok", "expiring"),
            "state": state,
            "access_expires_at": _iso(access_at),
            "refresh_expires_at": _iso(refresh_at),
            "refresh_days_left": round(max(0.0, refresh_at - self.clock()) / 86400, 2) if refresh_at else None,
            "live_orders_enabled": False,       # orders are not this module's business; see /api/live/execution
            # A local redirect endpoint, so the client id never appears in JSON responses.
            "auth_url": "/api/schwab/login" if state != "unconfigured" else None,
        }

    # ----- OAuth

    def authorize_url(self) -> str:
        if not configured():
            raise SchwabError("Schwab is not configured. Set SCHWAB_CLIENT_ID and SCHWAB_CLIENT_SECRET in .env.")
        state = secrets.token_urlsafe(16)
        now = self.clock()
        with self._lock:
            self._pending_states = {k: v for k, v in self._pending_states.items() if now - v < 900}
            self._pending_states[state] = now
        query = urlencode({"response_type": "code", "client_id": client_id(),
                           "redirect_uri": callback_url(), "state": state})
        return f"{AUTHORIZE_URL}?{query}"

    def _http_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        with self._lock:
            if self._http is None or self._http.is_closed or self._http_loop is not loop:
                self._http = httpx.AsyncClient(base_url=API_BASE, timeout=TIMEOUT, transport=self.transport,
                                               limits=httpx.Limits(max_connections=10, max_keepalive_connections=5))
                self._http_loop = loop
            return self._http

    async def aclose(self) -> None:
        with self._lock:
            inflight, self._inflight = self._inflight, None
            client, self._http, self._http_loop = self._http, None, None
        if inflight is not None and not inflight[1].done():
            inflight[1].cancel()
            try:
                await asyncio.wait_for(asyncio.shield(inflight[1]), timeout=1.0)
            except (asyncio.CancelledError, TimeoutError, Exception):
                pass
        if client is not None and not client.is_closed:
            await client.aclose()

    async def _token_request(self, form: dict, *, admitted: bool = False) -> dict:
        basic = base64.b64encode(f"{client_id()}:{_client_secret()}".encode()).decode()
        if not admitted:
            await self.limiter.acquire()
        try:
            response = await self._http_client().post(
                TOKEN_PATH_URL, data=form,
                headers={"Authorization": f"Basic {basic}", "Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise SchwabError(f"Schwab token request failed ({type(exc).__name__}).") from None
        if response.status_code != 200:
            code = ""
            try:
                code = str(response.json().get("error") or "")
            except ValueError:
                pass
            code = re.sub(r"[^a-z_]", "", code.lower())[:40]
            raise SchwabError(f"Schwab token request was rejected ({response.status_code}{' ' + code if code else ''}).",
                              401 if response.status_code in (400, 401) else 502)
        try:
            body = response.json()
        except ValueError:
            raise SchwabError("Schwab returned an unreadable token response.", 502) from None
        if not isinstance(body, dict) or not body.get("access_token"):
            raise SchwabError("Schwab returned an incomplete token response.", 502)
        return body

    async def authorize(self, redirect_url: str) -> dict:
        """Exchange the code from the browser redirect URL and save the login."""
        return self.complete(await self.exchange(redirect_url))

    def complete(self, record: dict) -> dict:
        """Save the login that ``exchange`` returned."""
        self._save(record)
        log.info("Schwab login completed; refresh token valid for 7 days.")
        return self.status()

    async def exchange(self, redirect_url: str) -> dict:
        """The token record for the code in the pasted browser redirect URL, not saved yet. Codes expire within about 30
        seconds. The URL must carry the state of a login started here, which works once."""
        if not configured():
            raise SchwabError("Schwab is not configured. Set SCHWAB_CLIENT_ID and SCHWAB_CLIENT_SECRET in .env.")
        parts = urlsplit((redirect_url or "").strip())
        query = parse_qs(parts.query)
        if query.get("error"):
            raise SchwabError("Schwab login was declined or cancelled.", 400)
        code = (query.get("code") or [""])[0]
        if not code:
            raise SchwabError("Paste the full redirect URL; it must contain code=.", 400)
        expected = urlsplit(callback_url())
        if (parts.scheme, parts.hostname) != (expected.scheme, expected.hostname):
            raise SchwabError("The redirect URL does not match the registered Schwab callback.", 400)
        returned_state = (query.get("state") or [""])[0]
        with self._lock:
            known = self._pending_states.pop(returned_state, None)
        if known is None or self.clock() - known > 900:
            raise SchwabError("Login state did not match. Start the Schwab login again.", 400)
        body = await self._token_request({"grant_type": "authorization_code", "code": code,
                                          "redirect_uri": callback_url()})
        if not body.get("refresh_token"):
            raise SchwabError("Schwab returned no refresh token.", 502)
        now = self.clock()
        return self._token_record(body, now, refresh_issued=now)

    def _token_record(self, body: dict, now: float, refresh_issued: float) -> dict:
        return {
            "access_token": body["access_token"],
            "refresh_token": body["refresh_token"],
            "token_type": body.get("token_type", "Bearer"),
            "scope": body.get("scope", ""),
            "id_token": body.get("id_token", ""),
            "access_expires_at": now + float(body.get("expires_in") or ACCESS_TTL),
            "refresh_issued_at": refresh_issued,
            "refresh_expires_at": refresh_issued + REFRESH_TTL,
            "updated_at": now,
        }

    async def _refresh(self, *, admitted: bool = False) -> str:
        version, token = self._version, self._load() or {}
        refresh_token = token.get("refresh_token")
        if not refresh_token:
            raise SchwabError("Schwab login required.", 401)
        try:
            body = await self._token_request({"grant_type": "refresh_token", "refresh_token": refresh_token},
                                             admitted=admitted)
        except SchwabError as exc:
            if exc.status == 401 and self._version == version:
                with self._lock:
                    self._invalid = True
                log.warning("Schwab refresh token was rejected; a new browser login is required.")
            raise
        if self._version != version:    # a new login, perhaps another person's, was saved meanwhile: it stays
            if newer := (self._load() or {}).get("access_token"):
                return newer
            raise SchwabError("Schwab login required.", 401)
        now = self.clock()
        rotated = body.get("refresh_token") and body["refresh_token"] != refresh_token
        issued = now if rotated else float(token.get("refresh_issued_at") or now)
        body.setdefault("refresh_token", refresh_token)
        record = self._token_record(body, now, refresh_issued=issued)
        if not rotated and token.get("refresh_expires_at"):
            record["refresh_expires_at"] = float(token["refresh_expires_at"])
        self._save(record)
        log.info("Schwab access token refreshed.")
        return record["access_token"]

    async def access_token(self, *, leave: int = 0) -> str:
        """Valid access token, refreshing single-flight when fewer than five minutes remain."""
        state = self.state()
        if state == "unconfigured":
            raise SchwabError("Schwab is not configured. Set SCHWAB_CLIENT_ID and SCHWAB_CLIENT_SECRET in .env.")
        if state == "needs_login":
            raise SchwabError("Schwab login required. Open Schwab login and paste the redirect URL.", 401)
        if state == "expired":
            raise SchwabError("Schwab refresh token expired. Log in again (weekly).", 401)
        token = self._token or {}
        if float(token.get("access_expires_at") or 0) - self.clock() > REFRESH_MARGIN:
            return token["access_token"]
        loop = asyncio.get_running_loop()
        with self._lock:
            current = self._inflight
            if current is not None and (current[0] is not loop or current[1].done()):
                current = None
        if current is None:
            # Admit against the caller's reserve BEFORE spawning the single-flight refresh task so a
            # rate-limited background caller never creates a shared failing refresh for priority callers,
            # and an already-admitted refresh is shared without duplicate refresh-token rotation.
            await self.limiter.acquire(leave=leave)
            with self._lock:
                token = self._token or {}
                if not self._invalid and float(token.get("access_expires_at") or 0) - self.clock() > REFRESH_MARGIN:
                    return token["access_token"]
                current = self._inflight
                if current is None or current[0] is not loop or current[1].done():
                    current = (loop, loop.create_task(self._refresh(admitted=True)))
                    self._inflight = current
        try:
            return await asyncio.shield(current[1])
        finally:
            with self._lock:
                if self._inflight is current and current[1].done():
                    self._inflight = None

    async def keep_fresh(self, stop: asyncio.Event, interval: float = 60.0) -> None:
        """Optional background task for the app lifespan: keep the access token ahead of its 30-minute expiry."""
        while not stop.is_set():
            if self.state() in ("ok", "expiring"):
                try:
                    await self.access_token()
                except SchwabError as exc:
                    log.warning("Schwab background refresh failed: %s", self.redact(str(exc)))
            try:
                await asyncio.wait_for(stop.wait(), interval)
            except TimeoutError:
                pass

    def access_expires_at(self) -> float | None:
        """Epoch seconds when the cached access token expires (None before login). No secrets."""
        token = self._load() or {}
        value = token.get("access_expires_at")
        return float(value) if value else None

    def invalidate_access(self) -> None:
        """Force the next access_token() call to refresh (e.g. the streamer denied the login)."""
        with self._lock:
            if self._token:
                self._token["access_expires_at"] = 0

    # ----- authenticated requests

    async def request(self, method: str, path: str, *, params=None, json_body=None, for_order=False) -> httpx.Response:
        if method != "GET" or json_body is not None or not READ_PATHS.fullmatch(path):
            raise SchwabError("This Schwab client is read-only.", 403)
        leave = 0 if for_order or path.startswith("/trader/") else self.limiter.kept
        token = await self.access_token(leave=leave)
        await self.limiter.acquire(leave=leave)
        try:
            response = await self._http_client().request(
                method, path, params=params, json=json_body,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise SchwabError(f"Schwab request failed ({type(exc).__name__}).") from None
        if response.status_code == 401:
            with self._lock:
                if self._token and self._token.get("access_token") == token:    # not a login saved in the meantime
                    self._token["access_expires_at"] = 0
            raise SchwabError("Schwab rejected the access token; it will refresh on the next request.", 503)
        if response.status_code == 429:
            raise SchwabError("Schwab rate limit reached (120/min). Retry shortly.", 429)
        if response.status_code >= 400:
            raise SchwabError(f"Schwab request failed ({response.status_code}).", 502 if response.status_code >= 500 else 400)
        return response

    async def _get_json(self, path: str, params: dict, for_order=False) -> dict:
        response = await self.request("GET", path, params=params, for_order=for_order)
        try:
            body = response.json()
        except ValueError:
            raise SchwabError("Schwab returned unreadable market data.", 502) from None
        if not isinstance(body, dict):
            raise SchwabError("Schwab returned unexpected market data.", 502)
        return body

    # ----- market data

    async def quotes(self, symbols: list[str], *, for_order=False) -> dict[str, dict]:
        """Level 1 quotes keyed by repo-style symbol (options without OSI padding). ``for_order``: may use what market data leaves."""
        wanted = [to_schwab_symbol(s) for s in symbols]
        body = await self._get_json(QUOTES_PATH, {"symbols": ",".join(wanted), "fields": "quote,reference",
                                                  "indicative": "false"}, for_order)
        received = int(time.time() * 1000)
        return {compact_symbol(k): normalize_quote(v, received) for k, v in body.items()
                if isinstance(v, dict) and isinstance(v.get("quote"), dict)}

    async def level_one_quotes(self, symbols: list[str]) -> dict[str, dict]:
        """REST quotes projected to the strict repo Level 1 shape (plus trade time, volume, delayed)."""
        return {symbol: level_one(quote) for symbol, quote in (await self.quotes(symbols)).items()}

    async def user_preference(self) -> dict:
        """GET /trader/v1/userPreference. Contains account numbers: never log or return it to the browser."""
        response = await self.request("GET", USER_PREFERENCE_PATH)
        try:
            body = response.json()
        except ValueError:
            raise SchwabError("Schwab returned unreadable user preferences.", 502) from None
        if isinstance(body, list):
            body = next((item for item in body if isinstance(item, dict)), None)
        if not isinstance(body, dict):
            raise SchwabError("Schwab returned unexpected user preferences.", 502)
        return body

    async def streamer_info(self) -> dict:
        """streamerInfo[0] from userPreference: socket URL and client ids for the Streamer LOGIN."""
        infos = (await self.user_preference()).get("streamerInfo")
        info = infos[0] if isinstance(infos, list) and infos and isinstance(infos[0], dict) else infos
        if not isinstance(info, dict):
            raise SchwabError("Schwab user preferences have no streamer info.", 502)
        missing = [key for key in STREAMER_KEYS if not info.get(key)]
        if missing:
            raise SchwabError(f"Schwab streamer info is missing {', '.join(missing)}.", 502)
        if not str(info["streamerSocketUrl"]).startswith("wss://"):
            raise SchwabError("Schwab streamer URL is not a secure WebSocket.", 502)
        return {key: str(info[key]) for key in STREAMER_KEYS}

    async def price_history(self, symbol: str, *, frequency_type: str = "minute", frequency: int = 1,
                            start_ms: int | None = None, end_ms: int | None = None,
                            period_type: str | None = None, period: int | None = None,
                            extended_hours: bool = False) -> list[dict]:
        """GET /marketdata/v1/pricehistory. Returns validated raw candles sorted by time:
        [{"datetime": epoch ms (bar start), "open", "high", "low", "close", "volume"}]. Read-only market data."""
        if frequency_type not in PRICE_HISTORY_FREQUENCY_TYPES:
            raise SchwabError("Unsupported Schwab price history frequency type.", 400)
        if frequency_type == "minute" and frequency not in PRICE_HISTORY_MINUTES:
            raise SchwabError("Schwab minute history supports 1, 5, 10, 15 or 30 minutes.", 400)
        if frequency_type != "minute" and frequency != 1:
            raise SchwabError("Schwab daily, weekly and monthly history use frequency 1.", 400)
        symbol = (symbol or "").strip().upper()
        if not re.fullmatch(r"[A-Z0-9.$/^-]{1,12}", symbol):
            raise SchwabError("Invalid symbol for Schwab price history.", 400)
        params: dict = {
            "symbol": symbol,
            "periodType": period_type or ("day" if frequency_type == "minute" else "year"),
            "frequencyType": frequency_type,
            "frequency": str(frequency),
            "needExtendedHoursData": "true" if extended_hours else "false",
            "needPreviousClose": "false",
        }
        if period is not None:
            params["period"] = str(int(period))
        if start_ms is not None:
            params["startDate"] = str(int(start_ms))
        if end_ms is not None:
            params["endDate"] = str(int(end_ms))
        body = await self._get_json(PRICE_HISTORY_PATH, params)
        candles = body.get("candles")
        if candles is None and body.get("empty"):
            return []
        if not isinstance(candles, list):
            raise SchwabError("Schwab returned unexpected price history.", 502)
        return normalize_price_history(candles)

    async def market_hours(self, day: date) -> dict:
        """GET /marketdata/v1/markets/equity: Schwab's own hours of the stock market on one day, as it states them."""
        return await self._get_json(MARKET_HOURS_PATH, {"date": day.isoformat()})

    async def expirations(self, symbol: str) -> list[str]:
        cached = self._expirations.get(symbol)
        if cached and time.monotonic() - cached[0] < 300:
            return cached[1]
        body = await self._get_json(EXPIRATIONS_PATH, {"symbol": symbol})
        dates = sorted({str(e.get("expirationDate"))[:10] for e in body.get("expirationList", [])
                        if isinstance(e, dict) and e.get("expirationDate") and e.get("standard", True) is not False})
        if len(self._expirations) > 100:
            self._expirations.clear()
        self._expirations[symbol] = (time.monotonic(), dates)
        return dates

    async def raw_chain(self, symbol: str, expiry: str | None = None, strike_count: int | None = None) -> dict:
        params = {"symbol": symbol, "contractType": "ALL", "includeUnderlyingQuote": "true", "strategy": "SINGLE"}
        if strike_count:
            params["strikeCount"] = str(strike_count)
        if expiry:
            params["fromDate"] = params["toDate"] = expiry
        body = await self._get_json(CHAINS_PATH, params)
        if str(body.get("status", "SUCCESS")).upper() != "SUCCESS":
            raise SchwabError("Schwab has no option chain for that symbol.", 404)
        return body

    async def chain(self, symbol: str, expiry: str | None = None, count: int = 10, center: float | None = None,
                    today: date | None = None) -> dict:
        """Same shape as option_chain.chain(): spot, spot_time, dates, expiry, contracts."""
        today = today or datetime.now(EASTERN).date()
        dates = [d for d in await self.expirations(symbol) if d >= today.isoformat()]
        expiry = expiry or next((d for d in dates if d > today.isoformat()), next(iter(dates), None))
        if not expiry:
            raise SchwabError("No Schwab expirations found. Choose an exact expiry date.", 404)
        body = await self.raw_chain(symbol, expiry, None if center else count)
        return normalize_chain(body, expiry=expiry, count=count, center=center, dates=dates)


# --------------------------------------------------------------------------- normalization

_OSI = re.compile(r"([A-Z.]{1,6})\s*(\d{6})([CP])(\d{8})")


def compact_symbol(symbol: str) -> str:
    """'SPY   261218C00600000' -> 'SPY261218C00600000' (the repo's option code); equities unchanged."""
    m = _OSI.fullmatch(symbol.strip())
    return "".join(m.groups()) if m else symbol.strip()


def to_schwab_symbol(symbol: str) -> str:
    """Repo option code -> Schwab OSI (root padded to six characters); equities unchanged."""
    m = _OSI.fullmatch(symbol.strip().upper())
    if not m:
        return symbol.strip().upper()
    root, expiry, side, strike = m.groups()
    return f"{root:<6}{expiry}{side}{strike}"


def parse_option(symbol: str) -> dict:
    m = _OSI.fullmatch(symbol.strip().upper())
    if not m:
        raise ValueError("Choose a standard US option contract (OSI symbol).")
    root, expiry, side, strike = m.groups()
    return dict(symbol="".join(m.groups()), underlying=root,
                expiry=datetime.strptime(expiry, "%y%m%d").date().isoformat(),
                kind="CALL" if side == "C" else "PUT", strike=float(Decimal(strike) / 1000))


def _num(value):
    """Schwab uses -999 and 'NaN' for missing values."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if out != out or out in (float("inf"), float("-inf")) or out <= _SENTINEL_NAN:
        return None
    return out


def _ms(value):
    out = _num(value)
    return int(out) if out and out > 0 else None


def normalize_option(raw: dict, received_ms: int) -> dict | None:
    try:
        info = parse_option(str(raw.get("symbol", "")))
    except ValueError:
        return None
    if _num(raw.get("multiplier")) not in (None, 100.0):
        return None  # adjusted / non-standard deliverable
    quote_time = _ms(raw.get("quoteTimeInLong"))
    trade_time = _ms(raw.get("tradeTimeInLong"))
    iv = _num(raw.get("volatility"))
    delayed = bool(raw.get("isDelayed"))
    last = _num(raw.get("last"))
    return dict(
        info, source="Schwab", history=[], time=quote_time or 0, delay=15 if delayed else 0, delayed=delayed,
        bid=_num(raw.get("bid")), ask=_num(raw.get("ask")), price=last if last is not None else _num(raw.get("mark")),
        mark=_num(raw.get("mark")), change=_num(raw.get("netChange")),
        delta=_num(raw.get("delta")),
        gamma=_num(raw.get("gamma")), theta=_num(raw.get("theta")), vega=_num(raw.get("vega")), rho=_num(raw.get("rho")),
        imp_vol=round(iv / 100, 6) if iv is not None else None,  # Schwab reports IV in percent
        volume=int(_num(raw.get("totalVolume")) or 0), open_interest=int(_num(raw.get("openInterest")) or 0),
        bid_size=_num(raw.get("bidSize")), ask_size=_num(raw.get("askSize")), last=last,
        quote_time_ms=quote_time, trade_time_ms=trade_time, recv_ts_ms=received_ms,
        quote_age_ms=(received_ms - quote_time) if quote_time else None,
        days_to_expiration=_num(raw.get("daysToExpiration")), in_the_money=raw.get("inTheMoney"),
        schwab_symbol=to_schwab_symbol(info["symbol"]),
    )


def normalize_chain(body: dict, *, expiry: str | None = None, count: int = 10, center: float | None = None,
                    dates: list[str] | None = None, received_ms: int | None = None) -> dict:
    received = received_ms or int(time.time() * 1000)
    underlying = body.get("underlying") if isinstance(body.get("underlying"), dict) else {}
    spot = _num(underlying.get("last")) or _num(underlying.get("mark")) or _num(body.get("underlyingPrice"))
    if not spot:
        raise SchwabError("Schwab returned no underlying price.", 502)
    spot_time = _ms(underlying.get("quoteTime")) or _ms(underlying.get("tradeTime"))
    rows = []
    for key in ("callExpDateMap", "putExpDateMap"):
        for strikes in (body.get(key) or {}).values():
            for options in (strikes or {}).values():
                for raw in options or []:
                    if isinstance(raw, dict):
                        row = normalize_option(raw, received)
                        if row and (expiry is None or row["expiry"] == expiry):
                            rows.append(row)
    seen = sorted({r["expiry"] for r in rows})
    expiry = expiry or (seen[0] if seen else None)
    strikes = sorted({r["strike"] for r in rows}, key=lambda v: abs(v - (center or spot)))[:count]
    chosen = sorted((r for r in rows if r["strike"] in strikes), key=lambda r: (r["strike"], r["kind"]))
    return dict(spot=spot, spot_time=spot_time, spot_bid=_num(underlying.get("bid")),
                spot_ask=_num(underlying.get("ask")), dates=dates if dates is not None else seen, expiry=expiry,
                contracts=chosen, source="Schwab", delayed=bool(underlying.get("delayed")) or any(r["delayed"] for r in chosen),
                recv_ts_ms=received)


def normalize_price_history(candles: list) -> list[dict]:
    """Keep well-formed pricehistory candles (finite positive prices, integer ms time), sorted and de-duplicated."""
    out: dict[int, dict] = {}
    for candle in candles:
        if not isinstance(candle, dict):
            continue
        when = candle.get("datetime")
        if isinstance(when, bool) or not isinstance(when, (int, float)) or when <= 0:
            continue
        values = [_num(candle.get(key)) for key in ("open", "high", "low", "close")]
        if any(v is None or v <= 0 for v in values):
            continue
        volume = _num(candle.get("volume"))
        out[int(when)] = {"datetime": int(when), "open": values[0], "high": values[1], "low": values[2],
                          "close": values[3], "volume": volume if volume is not None and volume >= 0 else 0}
    return [out[key] for key in sorted(out)]


def normalize_quote(entry: dict, received_ms: int) -> dict:
    q = entry.get("quote") or {}
    quote_time = _ms(q.get("quoteTime")) or _ms(q.get("quoteTimeInLong"))
    iv = _num(q.get("volatility"))
    delayed = entry.get("realtime") is False
    out = dict(
        symbol=compact_symbol(str(entry.get("symbol", ""))), asset_type=entry.get("assetMainType"), source="Schwab",
        bid=_num(q.get("bidPrice")), ask=_num(q.get("askPrice")), bid_size=_num(q.get("bidSize")),
        ask_size=_num(q.get("askSize")), last=_num(q.get("lastPrice")), mark=_num(q.get("mark")),
        volume=int(_num(q.get("totalVolume")) or 0), quote_time_ms=quote_time,
        trade_time_ms=_ms(q.get("tradeTime")) or _ms(q.get("tradeTimeInLong")), recv_ts_ms=received_ms,
        quote_age_ms=(received_ms - quote_time) if quote_time else None, delayed=delayed,
        close=_num(q.get("closePrice")), net_change=_num(q.get("netChange")),
        net_percent=_num(q.get("netPercentChange")),
        ranges=dict(day=(_num(q.get("lowPrice")), _num(q.get("highPrice"))),
                    year=(_num(q.get("52WeekLow")), _num(q.get("52WeekHigh")))),
    )
    if entry.get("assetMainType") == "OPTION":
        out.update(delta=_num(q.get("delta")), gamma=_num(q.get("gamma")), theta=_num(q.get("theta")),
                   vega=_num(q.get("vega")), rho=_num(q.get("rho")),
                   imp_vol=round(iv / 100, 6) if iv is not None else None,
                   open_interest=int(_num(q.get("openInterest")) or 0))
    return out


def level_one(quote: dict) -> dict:
    """Normalized REST quote -> repo Level 1 shape, comparable with schwab_stream quotes."""
    out = {key: quote.get(key) for key in L1_KEYS}
    for key in ("bid_size", "ask_size"):
        out[key] = int(out[key]) if out[key] is not None else None
    out.update(source="Schwab", trade_time_ms=quote.get("trade_time_ms"), volume=quote.get("volume"),
               delayed=bool(quote.get("delayed")), asset_type=quote.get("asset_type"), ranges=quote.get("ranges"))
    return out


# --------------------------------------------------------------------------- order builders (pure)

OPEN_INSTRUCTIONS = {"BUY_TO_OPEN": "SELL_TO_CLOSE", "SELL_TO_OPEN": "BUY_TO_CLOSE"}
INSTRUCTIONS = ("BUY_TO_OPEN", "SELL_TO_OPEN", "BUY_TO_CLOSE", "SELL_TO_CLOSE")
DURATIONS = ("DAY", "GOOD_TILL_CANCEL", "FILL_OR_KILL", "IMMEDIATE_OR_CANCEL")
SESSIONS = ("NORMAL", "AM", "PM", "SEAMLESS")


@dataclass
class BuiltOrder:
    payload: dict
    meta: dict = field(default_factory=dict)


def _price(value, name="price") -> str:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{name} must be a number.") from None
    if not d.is_finite() or d <= 0 or d > 100000:
        raise ValueError(f"{name} must be positive.")
    return str(d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _quantity(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_QUANTITY:
        raise ValueError(f"Quantity must be a whole number of contracts from 1 to {MAX_QUANTITY}.")
    return value


def _choice(value, allowed, name):
    if value not in allowed:
        raise ValueError(f"{name} must be one of {', '.join(allowed)}.")
    return value


def _leg(instruction: str, quantity: int, info: dict) -> dict:
    return {"instruction": instruction, "quantity": quantity,
            "instrument": {"symbol": to_schwab_symbol(info["symbol"]), "assetType": "OPTION"}}


def _expiry_meta(info: dict, opening: bool, now: datetime | None) -> dict:
    now = (now or datetime.now(EASTERN)).astimezone(EASTERN)
    expiry = date.fromisoformat(info["expiry"])
    if expiry < now.date() or (expiry == now.date() and now.time() >= dtime(16, 0)):
        raise ValueError("Contract has expired.")
    zero_dte = expiry == now.date()
    flatten = datetime.combine(expiry, FLATTEN_0DTE, EASTERN) if zero_dte else None
    if zero_dte and opening and now >= flatten:
        raise ValueError("0DTE entries are closed after 15:30 ET (mandatory flatten window).")
    return {"underlying": info["underlying"], "expiry": info["expiry"], "zero_dte": zero_dte,
            "flatten_by": flatten.isoformat() if flatten else None}


def build_single_option(symbol: str, instruction: str, quantity: int, price=None, *, order_type: str = "LIMIT",
                        duration: str = "DAY", session: str = "NORMAL", now: datetime | None = None) -> BuiltOrder:
    """Single-leg option order. LIMIT needs a price; MARKET must not have one."""
    info = parse_option(symbol)
    _choice(instruction, INSTRUCTIONS, "instruction")
    _choice(order_type, ("LIMIT", "MARKET"), "order_type")
    _choice(duration, DURATIONS, "duration")
    _choice(session, SESSIONS, "session")
    quantity = _quantity(quantity)
    meta = _expiry_meta(info, instruction.endswith("_OPEN"), now)
    payload = {"orderType": order_type, "session": session, "duration": duration,
               "orderStrategyType": "SINGLE", "complexOrderStrategyType": "NONE"}
    if order_type == "LIMIT":
        payload["price"] = _price(price)
    elif price is not None:
        raise ValueError("Market orders take no price.")
    payload["orderLegCollection"] = [_leg(instruction, quantity, info)]
    return BuiltOrder(payload, dict(meta, strategy="SINGLE", contracts=quantity))


def build_otoco(symbol: str, quantity: int, entry_price, target_price, stop_price, *,
                instruction: str = "BUY_TO_OPEN", stop_limit_price=None, duration: str = "DAY",
                exit_duration: str | None = None, session: str = "NORMAL", now: datetime | None = None) -> BuiltOrder:
    """1st-Triggers-OCO: a LIMIT entry that, once filled, places an OCO of profit target and stop."""
    info = parse_option(symbol)
    _choice(instruction, tuple(OPEN_INSTRUCTIONS), "instruction")
    _choice(duration, DURATIONS, "duration")
    exit_duration = _choice(exit_duration or ("DAY" if duration == "DAY" else "GOOD_TILL_CANCEL"), DURATIONS, "exit_duration")
    _choice(session, SESSIONS, "session")
    quantity = _quantity(quantity)
    entry, target, stop = _price(entry_price, "entry price"), _price(target_price, "target price"), _price(stop_price, "stop price")
    long = instruction == "BUY_TO_OPEN"
    e, t, s = Decimal(entry), Decimal(target), Decimal(stop)
    if long and not s < e < t:
        raise ValueError("For a long entry the stop must be below the entry and the target above it.")
    if not long and not t < e < s:
        raise ValueError("For a short entry the target must be below the entry and the stop above it.")
    meta = _expiry_meta(info, True, now)
    close = OPEN_INSTRUCTIONS[instruction]
    stop_order = {"orderStrategyType": "SINGLE", "session": session, "duration": exit_duration,
                  "orderType": "STOP", "stopPrice": stop}
    if stop_limit_price is not None:
        limit = _price(stop_limit_price, "stop limit price")
        if (long and Decimal(limit) > s) or (not long and Decimal(limit) < s):
            raise ValueError("Stop limit price must be at or beyond the stop price.")
        stop_order.update(orderType="STOP_LIMIT", price=limit)
    stop_order["orderLegCollection"] = [_leg(close, quantity, info)]
    payload = {
        "orderStrategyType": "TRIGGER", "session": session, "duration": duration, "orderType": "LIMIT",
        "complexOrderStrategyType": "NONE", "price": entry,
        "orderLegCollection": [_leg(instruction, quantity, info)],
        "childOrderStrategies": [{
            "orderStrategyType": "OCO",
            "childOrderStrategies": [
                {"orderStrategyType": "SINGLE", "session": session, "duration": exit_duration, "orderType": "LIMIT",
                 "price": target, "orderLegCollection": [_leg(close, quantity, info)]},
                stop_order,
            ],
        }],
    }
    risk = abs(e - s) * 100 * quantity
    return BuiltOrder(payload, dict(meta, strategy="OTOCO", contracts=quantity,
                                    max_loss=float(risk), max_gain=float(abs(t - e) * 100 * quantity)))


def build_vertical(long_symbol: str, short_symbol: str, quantity: int, price, *, order_type: str | None = None,
                   opening: bool = True, duration: str = "DAY", session: str = "NORMAL",
                   now: datetime | None = None) -> BuiltOrder:
    """Two-leg vertical spread. order_type defaults to NET_DEBIT or NET_CREDIT from the structure."""
    long_info, short_info = parse_option(long_symbol), parse_option(short_symbol)
    if long_info["underlying"] != short_info["underlying"]:
        raise ValueError("Vertical legs must share an underlying.")
    if long_info["expiry"] != short_info["expiry"]:
        raise ValueError("Vertical legs must share an expiry.")
    if long_info["kind"] != short_info["kind"]:
        raise ValueError("Vertical legs must both be calls or both be puts.")
    if long_info["strike"] == short_info["strike"]:
        raise ValueError("Vertical legs need different strikes.")
    _choice(duration, DURATIONS, "duration")
    _choice(session, SESSIONS, "session")
    quantity = _quantity(quantity)
    calls = long_info["kind"] == "CALL"
    debit = (long_info["strike"] < short_info["strike"]) if calls else (long_info["strike"] > short_info["strike"])
    if not opening:
        debit = not debit  # closing reverses the cash flow
    natural = "NET_DEBIT" if debit else "NET_CREDIT"
    order_type = order_type or natural
    _choice(order_type, ("NET_DEBIT", "NET_CREDIT", "LIMIT"), "order_type")
    if order_type != "LIMIT" and order_type != natural:
        raise ValueError(f"This spread is a {natural.replace('NET_', '').lower()}; use {natural}.")
    net = _price(price)
    width = Decimal(str(abs(long_info["strike"] - short_info["strike"])))
    if Decimal(net) >= width:
        raise ValueError("Spread price must be below the strike width.")
    meta = _expiry_meta(long_info, opening, now)
    long_instr, short_instr = ("BUY_TO_OPEN", "SELL_TO_OPEN") if opening else ("SELL_TO_CLOSE", "BUY_TO_CLOSE")
    payload = {
        "orderType": order_type, "session": session, "price": net, "duration": duration,
        "orderStrategyType": "SINGLE", "complexOrderStrategyType": "VERTICAL",
        "orderLegCollection": [_leg(long_instr, quantity, long_info), _leg(short_instr, quantity, short_info)],
    }
    n = Decimal(net)
    max_loss = (n if debit else width - n) * 100 * quantity
    max_gain = (width - n if debit else n) * 100 * quantity
    return BuiltOrder(payload, dict(meta, strategy="VERTICAL", contracts=quantity, debit=debit, width=float(width),
                                    max_loss=float(max_loss) if opening else None,
                                    max_gain=float(max_gain) if opening else None))


def preview(order: BuiltOrder) -> dict:
    """Local preview. No network."""
    warnings = []
    if order.meta.get("zero_dte"):
        warnings.append(f"0DTE: flatten by {order.meta['flatten_by']} (15:30 ET).")
    return {"mode": "preview", "payload": order.payload, "meta": order.meta, "live_orders_enabled": False,
            "warnings": warnings}


# --------------------------------------------------------------------------- singleton

_client: SchwabClient | None = None
_client_lock = threading.Lock()


def get_client() -> SchwabClient:
    global _client
    with _client_lock:
        if _client is None:
            _client = SchwabClient()
        return _client


def set_client(client: SchwabClient | None) -> None:
    """Test hook."""
    global _client
    with _client_lock:
        _client = client
