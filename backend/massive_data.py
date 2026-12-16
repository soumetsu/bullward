"""Massive (formerly Polygon.io) aggregate bars for backtest history.

Read-only market data on one pooled httpx2 AsyncClient per event loop. Tier 2 / research only: nothing here
runs in the Tier 1 hot path.

Endpoint: GET https://api.massive.com/v2/aggs/ticker/{ticker}/range/{multiplier}/{timespan}/{from}/{to}
  params: adjusted (true|false), sort (asc), limit (<= 50000 base aggregates)
  from/to: YYYY-MM-DD or epoch milliseconds (both inclusive). Bars are keyed by the window start ``t`` (ms UTC).
  response: {ticker, status ("OK"|"DELAYED"), adjusted, queryCount, resultsCount, count,
             results: [{o, h, l, c, v, vw, n, t}], next_url}
  Pagination follows ``next_url`` (same host only); the key is sent in the Authorization header, never in a URL.

Measured live 2026-12-16 with the configured key (AAPL):
  * day, hour, 5-minute and 1-minute bars are available back to about two years (2024-12-16); earlier
    windows return 403 NOT_AUTHORIZED "Your plan doesn't include this data timeframe".
  * same-day intraday windows also return 403 (the plan has no same-day intraday data); daily status is DELAYED.
  * intraday results include pre-market, post-market and overnight bars.
  * no rate-limit headers were returned; 429 is handled with bounded exponential backoff.

The key comes only from MASSIVE_API_KEY via settings.setting(); it never appears in results, errors or logs.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

import httpx2 as httpx  # declared in requirements.txt; same API as httpx

from .settings import setting

log = logging.getLogger(__name__)

BASE_URL = "https://api.massive.com"
ALLOWED_HOSTS = ("api.massive.com", "api.polygon.io")
AGGS_PATH = "/v2/aggs/ticker/{ticker}/range/{multiplier}/{timespan}/{start}/{end}"
KEY_NAME = "MASSIVE_API_KEY"
TIMEOUT = httpx.Timeout(20.0, connect=4.0)
PAGE_LIMIT = 50_000
MAX_PAGES = 40
MAX_RETRIES = 5
BASE_BACKOFF = 2.0
MAX_BACKOFF = 30.0
TIMESPANS = ("minute", "hour", "day", "week", "month")
INTERVALS = {  # repo interval -> (multiplier, timespan)
    "1m": (1, "minute"), "5m": (5, "minute"), "15m": (15, "minute"), "30m": (30, "minute"),
    "1h": (1, "hour"), "1d": (1, "day"),
}
STATUSES = ("ok", "unconfigured", "unauthorized", "not_entitled", "rate_limited", "error")
_TICKER = re.compile(r"[A-Z0-9][A-Z0-9.:-]{0,15}")  # leading alnum: never "." / ".." (no path traversal)
NEXT_PATH_PREFIX = "/v2/aggs/"
_KEY_PARAMS = ("apikey", "api_key")


class MassiveError(Exception):
    """Sanitized error with a machine status from STATUSES. The message never contains the API key."""

    def __init__(self, message: str, status: str = "error", http_status: int | None = None):
        super().__init__(message)
        self.status = status
        self.http_status = http_status


def api_key() -> str:
    return setting(KEY_NAME)


def configured() -> bool:
    return bool(api_key())


def _num(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and out not in (float("inf"), float("-inf")) else None


def normalize_results(results) -> list[dict]:
    """Keep well-formed aggregate rows (positive prices, integer ms window start), sorted and de-duplicated."""
    out: dict[int, dict] = {}
    for row in results if isinstance(results, list) else ():
        if not isinstance(row, dict):
            continue
        when = row.get("t")
        if isinstance(when, bool) or not isinstance(when, (int, float)) or when <= 0:
            continue
        values = [_num(row.get(key)) for key in ("o", "h", "l", "c")]
        if any(v is None or v <= 0 for v in values):
            continue
        volume = _num(row.get("v"))
        vwap = _num(row.get("vw"))
        trades = _num(row.get("n"))
        out[int(when)] = {"t": int(when), "o": values[0], "h": values[1], "l": values[2], "c": values[3],
                          "v": volume if volume is not None and volume >= 0 else 0.0,
                          "vw": vwap if vwap is not None and vwap > 0 else None,
                          "n": int(trades) if trades is not None and trades >= 0 else None}
    return [out[key] for key in sorted(out)]


def _message(response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    text = str(body.get("message") or body.get("error") or "")
    text = re.sub(r"https?://\S+", "", text)  # drop upgrade links and anything URL-shaped
    return re.sub(r"\s+", " ", text).strip()[:160]


def _status_text(response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    return str(body.get("status") or "").upper() if isinstance(body, dict) else ""


def _safe_next(next_url: str) -> str | None:
    """Return an aggregates next-page URL on an allowed host (default port, no userinfo, /v2/aggs/ path, no dot
    segments) with any apiKey/api_key parameter removed, or None if unsafe. The Bearer key goes only there."""
    try:
        parts = urlsplit(next_url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or parts.hostname not in ALLOWED_HOSTS:
        return None
    if parts.username is not None or parts.password is not None or "@" in parts.netloc or port not in (None, 443):
        return None
    path = parts.path
    if not path.startswith(NEXT_PATH_PREFIX) or ".." in unquote(path) or "\\" in unquote(path):
        return None
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                       if k.lower() not in _KEY_PARAMS])
    return urlunsplit(("https", parts.hostname, path, query, ""))


class MassiveClient:
    """Pooled async client for aggregates. Locks guard in-memory state only, never a network await."""

    def __init__(self, *, transport=None, sleep=None, key=None, max_retries: int = MAX_RETRIES,
                 base_backoff: float = BASE_BACKOFF, max_backoff: float = MAX_BACKOFF, max_pages: int = MAX_PAGES):
        self.transport = transport
        self._sleep = sleep or asyncio.sleep
        self._key = key  # test hook; production reads MASSIVE_API_KEY on each call
        self.max_retries, self.base_backoff, self.max_backoff = max_retries, base_backoff, max_backoff
        self.max_pages = max_pages
        self._lock = threading.Lock()
        self._http: httpx.AsyncClient | None = None
        self._http_loop: asyncio.AbstractEventLoop | None = None

    def __repr__(self) -> str:
        return f"<MassiveClient configured={configured() if self._key is None else bool(self._key)}>"

    def _api_key(self) -> str:
        return self._key if self._key is not None else api_key()

    def redact(self, text: str) -> str:
        key = self._api_key()
        return text.replace(key, "***") if key and len(key) >= 4 else text

    def _http_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        with self._lock:
            if self._http is None or self._http.is_closed or self._http_loop is not loop:
                self._http = httpx.AsyncClient(base_url=BASE_URL, timeout=TIMEOUT, transport=self.transport,
                                               limits=httpx.Limits(max_connections=6, max_keepalive_connections=4))
                self._http_loop = loop
            return self._http

    async def aclose(self) -> None:
        with self._lock:
            client, self._http, self._http_loop = self._http, None, None
        if client is not None and not client.is_closed:
            await client.aclose()

    def _backoff(self, attempt: int, response) -> float:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                return min(self.max_backoff, max(0.0, float(retry_after)))
            except ValueError:
                pass
        return min(self.max_backoff, self.base_backoff * (2 ** attempt))

    async def _get(self, url: str, params: dict | None) -> dict:
        key = self._api_key()
        headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
        for attempt in range(self.max_retries + 1):
            try:
                response = await self._http_client().get(url, params=params, headers=headers)
            except httpx.HTTPError as exc:
                raise MassiveError(f"Massive request failed ({type(exc).__name__}).", "error") from None
            code = response.status_code
            if code == 429:
                if attempt >= self.max_retries:
                    raise MassiveError("Massive rate limit reached; retries exhausted. Try again in a minute.",
                                       "rate_limited", 429)
                delay = self._backoff(attempt, response)
                log.info("Massive rate limited; backing off %.1fs (attempt %d).", delay, attempt + 1)
                await self._sleep(delay)
                continue
            if code == 401:
                raise MassiveError("Massive rejected the API key (unauthorized).", "unauthorized", 401)
            if code == 403:
                status, detail = _status_text(response), self.redact(_message(response))
                kind = "not_entitled" if status in ("NOT_AUTHORIZED", "NOT_ENTITLED") or "plan" in detail.lower() \
                    else "unauthorized"
                text = "Massive plan does not include this data" if kind == "not_entitled" else "Massive access denied"
                raise MassiveError(f"{text}{': ' + detail if detail else '.'}", kind, 403)
            if code >= 400:
                raise MassiveError(f"Massive request failed ({code}).", "error", code)
            try:
                body = response.json()
            except ValueError:
                raise MassiveError("Massive returned unreadable aggregates.", "error", code) from None
            if not isinstance(body, dict):
                raise MassiveError("Massive returned unexpected aggregates.", "error", code)
            if str(body.get("status") or "").upper() == "ERROR":
                raise MassiveError(f"Massive error: {self.redact(_message(response)) or 'unknown'}.", "error", code)
            return body
        raise MassiveError("Massive rate limit reached.", "rate_limited", 429)  # pragma: no cover

    async def aggregates(self, symbol: str, multiplier: int, timespan: str, start_ms: int, end_ms: int, *,
                         adjusted: bool = True, limit: int = PAGE_LIMIT) -> dict:
        """All aggregate rows for [start_ms, end_ms] (inclusive, provider semantics), following next_url.

        Returns {"status": "ok", "delayed": bool, "pages": int, "truncated": bool, "results": [...]}.
        Raises MassiveError with status unconfigured / unauthorized / not_entitled / rate_limited / error."""
        if not self._api_key():
            raise MassiveError("Massive is not configured. Set MASSIVE_API_KEY in .env.", "unconfigured")
        ticker = (symbol or "").strip().upper()
        if not _TICKER.fullmatch(ticker):
            raise MassiveError("Invalid ticker for Massive aggregates.", "error", 400)
        if timespan not in TIMESPANS or not 1 <= int(multiplier) <= 1440:
            raise MassiveError("Unsupported Massive aggregate size.", "error", 400)
        if int(end_ms) < int(start_ms):
            raise MassiveError("Massive aggregate range is empty.", "error", 400)
        path = AGGS_PATH.format(ticker=ticker, multiplier=int(multiplier), timespan=timespan,
                                start=int(start_ms), end=int(end_ms))
        params = {"adjusted": "true" if adjusted else "false", "sort": "asc",
                  "limit": str(max(1, min(PAGE_LIMIT, int(limit))))}
        rows: list = []
        delayed = False
        pages = 0
        truncated = False
        url, query = path, params
        while url:
            body = await self._get(url, query)
            pages += 1
            delayed = delayed or str(body.get("status") or "").upper() == "DELAYED"
            results = body.get("results")
            if isinstance(results, list):
                rows.extend(results)
            next_url = body.get("next_url")
            if not next_url:
                break
            if pages >= self.max_pages:
                truncated = True
                break
            url, query = _safe_next(str(next_url)), None
            if url is None:
                log.warning("Massive next_url pointed at an unexpected host; stopping pagination.")
                truncated = True
                break
        return {"status": "ok", "delayed": delayed, "pages": pages, "truncated": truncated,
                "results": normalize_results(rows)}

    async def interval_aggregates(self, symbol: str, interval: str, start_ms: int, end_ms: int, *,
                                  adjusted: bool = True) -> dict:
        if interval not in INTERVALS:
            raise MassiveError(f"Unsupported interval {interval!r} for Massive.", "error", 400)
        multiplier, timespan = INTERVALS[interval]
        return await self.aggregates(symbol, multiplier, timespan, start_ms, end_ms, adjusted=adjusted)


_client: MassiveClient | None = None
_client_lock = threading.Lock()


def get_client() -> MassiveClient:
    global _client
    with _client_lock:
        if _client is None:
            _client = MassiveClient()
        return _client


def set_client(client: MassiveClient | None) -> None:
    """Test hook."""
    global _client
    with _client_lock:
        _client = client
