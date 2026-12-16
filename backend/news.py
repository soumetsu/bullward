"""Massive (formerly Polygon.io) news client for the Tier-2 AI supervisor.

Tier-2 only: nothing here may run inside the deterministic fast loop. Calls use short timeouts,
a TTL cache with in-flight de-duplication and degrade to stale or empty results with a status field.

Endpoint: GET https://api.massive.com/v2/reference/news
  params: ticker, published_utc.gte, order (asc|desc), sort (published_utc), limit (<= 1000)
  response: {status, request_id, count, next_url, results: [{id, title, author, description,
             published_utc, article_url, tickers, keywords, publisher{name,...},
             insights[{ticker, sentiment, sentiment_reasoning}]}]}

The API key is read from the MASSIVE_API_KEY environment setting only. It is sent in the
Authorization header (never the URL), and it never appears in results, errors, logs or repr output.
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from datetime import UTC, datetime, timedelta

import httpx2 as httpx  # declared in requirements.txt; same API as httpx

from .settings import setting

BASE_URL = "https://api.massive.com"
NEWS_PATH = "/v2/reference/news"
KEY_NAME = "MASSIVE_API_KEY"
ENABLE_NAME = "BULLWARD_AI_NEWS"
DEFAULT_TTL = 180.0
STALE_GRACE = 1800.0
DEFAULT_LIMIT = 10
MAX_LIMIT = 50
LOOKBACK = timedelta(hours=48)
TIMEOUT = httpx.Timeout(4.0, connect=2.0)
WAIT_TIMEOUT = 6.0
MAX_CACHE = 256
MACRO_TERMS = (
    "fed", "fomc", "powell", "rate cut", "rate hike", "interest rate", "cpi", "inflation", "ppi",
    "jobs report", "payroll", "nonfarm", "unemployment", "gdp", "treasury", "yield", "tariff",
    "recession", "opec", "earnings", "guidance", "downgrade", "upgrade", "sec ", "lawsuit", "fda",
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
_SPACES = re.compile(r"\s+")

_lock = threading.Lock()  # guards dictionaries only; never held across network I/O
_cache: dict[tuple, tuple[float, dict]] = {}
_inflight_sync: dict[tuple, threading.Event] = {}
_inflight_async: dict[tuple, asyncio.Future] = {}
_sync_client: httpx.Client | None = None
_async_client: httpx.AsyncClient | None = None
_async_loop: asyncio.AbstractEventLoop | None = None
_transport_override: list = [None]  # test hook only (see install_transport)


# --------------------------------------------------------------------------- configuration

def news_enabled_default() -> bool:
    """Whether AI prompts include news when a caller does not say. Off unless BULLWARD_AI_NEWS is truthy."""
    return setting(ENABLE_NAME).lower() in ("1", "true", "yes", "on")


def resolve_ignore_news(ignore_news: bool | None) -> bool:
    """Explicit flag wins; otherwise ignore news unless BULLWARD_AI_NEWS enables it.

    Fast 0DTE or scalping sessions without major macro, Fed or earnings events may pass
    ignore_news=True to skip the fetch entirely and keep the supervisor prompt short.
    """
    return (not news_enabled_default()) if ignore_news is None else bool(ignore_news)


def configured() -> bool:
    return bool(_api_key())


def _api_key() -> str:
    return setting(KEY_NAME)


# --------------------------------------------------------------------------- clients

def _headers(key: str) -> dict:
    return {"Authorization": f"Bearer {key}", "Accept": "application/json"}


def _get_sync_client(transport=None) -> httpx.Client:
    global _sync_client
    with _lock:
        if _sync_client is None or _sync_client.is_closed:
            _sync_client = httpx.Client(base_url=BASE_URL, timeout=TIMEOUT, transport=transport,
                                        limits=httpx.Limits(max_connections=8, max_keepalive_connections=4))
        return _sync_client


def _get_async_client(transport=None) -> httpx.AsyncClient:
    """One pooled client per running loop. A loop change (e.g. asyncio.run) gets a fresh client."""
    global _async_client, _async_loop
    loop = asyncio.get_running_loop()
    with _lock:
        if _async_client is None or _async_client.is_closed or _async_loop is not loop:
            _async_client = httpx.AsyncClient(base_url=BASE_URL, timeout=TIMEOUT, transport=transport,
                                              limits=httpx.Limits(max_connections=8, max_keepalive_connections=4))
            _async_loop = loop
        return _async_client


async def aclose() -> None:
    """Close the pooled async client (call from the owning loop at shutdown)."""
    global _async_client, _async_loop
    with _lock:
        client, _async_client, _async_loop = _async_client, None, None
    if client is not None and not client.is_closed:
        await client.aclose()


def close() -> None:
    """Close the pooled sync client."""
    global _sync_client
    with _lock:
        client, _sync_client = _sync_client, None
    if client is not None and not client.is_closed:
        client.close()


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def install_transport(transport) -> None:
    """Test hook: rebuild both pooled clients over the given transport (e.g. httpx.MockTransport)."""
    global _sync_client, _async_client, _async_loop
    close()
    with _lock:
        _async_client, _async_loop = None, None
        _sync_client = httpx.Client(base_url=BASE_URL, timeout=TIMEOUT, transport=transport)
        _transport_override[0] = transport


# --------------------------------------------------------------------------- normalization

def _clean(value, limit: int) -> str:
    """Untrusted publisher text: strip control characters, collapse whitespace, cap length."""
    if not isinstance(value, str):
        return ""
    text = _SPACES.sub(" ", _CONTROL.sub(" ", value)).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _is_macro(item: dict) -> bool:
    text = " ".join([item["title"], " ".join(item["keywords"])]).lower()  # descriptions over-trigger
    return any(term in text for term in MACRO_TERMS)


def normalize_item(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    title = _clean(raw.get("title"), 200)
    if not title:
        return None
    publisher = raw.get("publisher") if isinstance(raw.get("publisher"), dict) else {}
    tickers = [t for t in raw.get("tickers") or [] if isinstance(t, str)][:8]
    keywords = [_clean(k, 40) for k in raw.get("keywords") or [] if isinstance(k, str)][:6]
    insights = []
    for entry in raw.get("insights") or []:
        if isinstance(entry, dict) and isinstance(entry.get("ticker"), str):
            sentiment = entry.get("sentiment")
            insights.append({
                "ticker": entry["ticker"][:12],
                "sentiment": sentiment if sentiment in ("positive", "neutral", "negative") else "unknown",
                "reasoning": _clean(entry.get("sentiment_reasoning"), 160),
            })
    url = raw.get("article_url")
    item = {
        "id": _clean(raw.get("id"), 80),
        "title": title,
        "publisher": _clean(publisher.get("name"), 60),
        "published_utc": _clean(raw.get("published_utc"), 32),
        "tickers": tickers,
        "url": url if isinstance(url, str) and url.startswith(("https://", "http://")) else "",
        "description": _clean(raw.get("description"), 280),
        "keywords": keywords,
        "insights": insights[:8],
    }
    item["macro"] = _is_macro(item)
    return item


def _result(status, scope, ticker, items=(), error=None, fetched_at=None):
    return {"status": status, "scope": scope, "ticker": ticker, "items": list(items),
            "fetched_at": fetched_at, "error": error}


def _params(ticker, limit, now):
    params = {"order": "desc", "sort": "published_utc", "limit": max(1, min(int(limit), MAX_LIMIT)),
              "published_utc.gte": (now - LOOKBACK).strftime("%Y-%m-%dT%H:%M:%SZ")}
    if ticker:
        params["ticker"] = ticker
    return params


def _parse(response, scope, ticker):
    fetched = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if response.status_code != 200:
        code = response.status_code
        kind = "unauthorized" if code in (401, 403) else "rate_limited" if code == 429 else f"http_{code}"
        return _result("error", scope, ticker, error=kind, fetched_at=fetched)
    try:
        body = response.json()
    except ValueError:
        return _result("error", scope, ticker, error="malformed", fetched_at=fetched)
    rows = body.get("results") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        return _result("error", scope, ticker, error="malformed", fetched_at=fetched)
    items = [item for item in map(normalize_item, rows) if item]
    return _result("ok" if items else "empty", scope, ticker, items, fetched_at=fetched)


def _key(ticker, limit):
    return ("market" if not ticker else "ticker", (ticker or "").upper(), int(limit))


def _scope(ticker):
    return "ticker" if ticker else "market"


def _cached(key, now):
    entry = _cache.get(key)
    if entry and entry[0] > now:
        return entry[1]
    return None


def _store(key, result, ttl, now):
    if result["status"] in ("ok", "empty"):
        _cache[key] = (now + ttl, result)
        if len(_cache) > MAX_CACHE:
            for stale in sorted(_cache, key=lambda k: _cache[k][0])[: len(_cache) - MAX_CACHE]:
                _cache.pop(stale, None)


def _degrade(key, failure, now):
    """Serve the last good result as stale when within the grace window."""
    entry = _cache.get(key)
    if entry and entry[0] + STALE_GRACE > now:
        return {**entry[1], "status": "stale", "error": failure["error"]}
    return failure


def _normalize_ticker(ticker):
    if ticker is None:
        return None
    ticker = str(ticker).strip().upper()
    return ticker if re.fullmatch(r"[A-Z0-9.\-:]{1,16}", ticker) else None


# --------------------------------------------------------------------------- fetch

def fetch_news_sync(ticker: str | None = None, *, limit: int = DEFAULT_LIMIT, ttl: float = DEFAULT_TTL) -> dict:
    """Blocking fetch for sync callers (decision threads). Ticker None means market-wide news."""
    ticker = _normalize_ticker(ticker)
    scope = _scope(ticker)
    key = _key(ticker, limit)
    api_key = _api_key()
    if not api_key:
        return _result("unconfigured", scope, ticker, error="missing_key")
    now = time.monotonic()
    with _lock:
        hit = _cached(key, now)
        if hit is not None:
            return hit
        waiter = _inflight_sync.get(key)
        owner = waiter is None
        if owner:
            waiter = _inflight_sync[key] = threading.Event()
    if not owner:
        waiter.wait(WAIT_TIMEOUT)
        with _lock:
            hit = _cached(key, time.monotonic())
            return hit if hit is not None else _degrade(key, _result("error", scope, ticker, error="busy"),
                                                        time.monotonic())
    try:
        try:
            client = _get_sync_client(_transport_override[0])
            response = client.get(NEWS_PATH, params=_params(ticker, limit, datetime.now(UTC)),
                                  headers=_headers(api_key))
            result = _parse(response, scope, ticker)
        except httpx.TimeoutException:
            result = _result("error", scope, ticker, error="timeout")
        except httpx.HTTPError:
            result = _result("error", scope, ticker, error="network")
        now = time.monotonic()
        with _lock:
            _store(key, result, ttl, now)
            return result if result["status"] in ("ok", "empty") else _degrade(key, result, now)
    finally:
        with _lock:
            _inflight_sync.pop(key, None)
        waiter.set()


async def fetch_news(ticker: str | None = None, *, limit: int = DEFAULT_LIMIT, ttl: float = DEFAULT_TTL) -> dict:
    """Async fetch on the pooled AsyncClient. Concurrent identical requests share one call."""
    ticker = _normalize_ticker(ticker)
    scope = _scope(ticker)
    key = _key(ticker, limit)
    api_key = _api_key()
    if not api_key:
        return _result("unconfigured", scope, ticker, error="missing_key")
    loop = asyncio.get_running_loop()
    flight_key = (id(loop), key)
    with _lock:
        hit = _cached(key, time.monotonic())
        if hit is not None:
            return hit
        future = _inflight_async.get(flight_key)
        owner = future is None
        if owner:
            future = _inflight_async[flight_key] = loop.create_future()
    if not owner:
        try:
            return await asyncio.wait_for(asyncio.shield(future), WAIT_TIMEOUT)
        except (asyncio.TimeoutError, Exception):
            return _degrade(key, _result("error", scope, ticker, error="busy"), time.monotonic())
    result = None
    try:
        try:
            client = _get_async_client(_transport_override[0])
            response = await client.get(NEWS_PATH, params=_params(ticker, limit, datetime.now(UTC)),
                                        headers=_headers(api_key))
            result = _parse(response, scope, ticker)
        except httpx.TimeoutException:
            result = _result("error", scope, ticker, error="timeout")
        except httpx.HTTPError:
            result = _result("error", scope, ticker, error="network")
        now = time.monotonic()
        with _lock:
            _store(key, result, ttl, now)
            if result["status"] not in ("ok", "empty"):
                result = _degrade(key, result, now)
        return result
    finally:
        with _lock:
            _inflight_async.pop(flight_key, None)
        if not future.done():
            future.set_result(result or _result("error", scope, ticker, error="cancelled"))


# --------------------------------------------------------------------------- prompt helpers

def _sentiment_tag(item, focus):
    picks = [i for i in item["insights"] if not focus or i["ticker"] == focus] or item["insights"][:1]
    if not picks:
        return ""
    mark = {"positive": "+", "negative": "-", "neutral": "0"}.get(picks[0]["sentiment"], "?")
    return f" [{picks[0]['ticker']}:{mark}]"


def summarize_for_prompt(results, *, max_items: int = 6, max_chars: int = 1200, focus: str | None = None) -> str:
    """Compact, de-duplicated, newest-first news digest for an LLM prompt.

    Accepts one fetch result or a list of them. Macro-tagged items are kept first when trimming.
    Returns "" when there is nothing usable. The text is untrusted data, not instructions.
    """
    if isinstance(results, dict):
        results = [results]
    seen, items, notes = set(), [], []
    for result in results or []:
        if not isinstance(result, dict):
            continue
        if result.get("status") == "stale":
            notes.append(f"{result.get('scope')} news stale ({result.get('error')})")
        for item in result.get("items") or []:
            marker = item.get("id") or item.get("title")
            if marker in seen:
                continue
            seen.add(marker)
            items.append(item)
    if not items:
        return ""
    focus = _normalize_ticker(focus)
    items.sort(key=lambda i: i.get("published_utc") or "", reverse=True)
    items.sort(key=lambda i: not (i.get("macro") or (focus and focus in i.get("tickers", []))))
    lines = []
    used = 0
    for item in items[:max(0, max_items)]:
        stamp = (item.get("published_utc") or "")[:16]
        line = f"- {stamp} {item.get('publisher') or '?'}{_sentiment_tag(item, focus)}: {item['title']}"
        if item.get("macro"):
            line += " (macro/catalyst)"
        if used + len(line) + 1 > max_chars:
            break
        lines.append(line)
        used += len(line) + 1
    if notes:
        lines.append("Note: " + "; ".join(notes))
    return "\n".join(lines)[:max_chars]


def news_context(symbol: str | None, *, ignore_news: bool | None = None, limit: int = 8,
                 max_items: int = 6, max_chars: int = 1200, fetch=None) -> dict | None:
    """Ticker plus market news for a supervisor prompt, or None when news is ignored.

    When ignored, no fetch of any kind happens. ``fetch`` defaults to fetch_news_sync and exists for tests.
    Returns {"status", "summary", "count"} where status is ok, stale, empty, unconfigured or error.
    """
    if resolve_ignore_news(ignore_news):
        return None
    fetch = fetch or fetch_news_sync
    results = [fetch(symbol, limit=limit)] if _normalize_ticker(symbol) else []
    results.append(fetch(None, limit=limit))
    summary = summarize_for_prompt(results, max_items=max_items, max_chars=max_chars, focus=symbol)
    statuses = [r.get("status") for r in results]
    status = ("ok" if "ok" in statuses else "stale" if "stale" in statuses else
              "unconfigured" if "unconfigured" in statuses else "empty" if "empty" in statuses else "error")
    if summary and status not in ("ok", "stale"):
        status = "stale"
    return {"status": status, "summary": summary, "count": sum(line.startswith("- ") for line in summary.splitlines())}


async def news_context_async(symbol: str | None, *, ignore_news: bool | None = None, limit: int = 8,
                             max_items: int = 6, max_chars: int = 1200) -> dict | None:
    """Async variant for a persistent engine loop; same contract as news_context."""
    if resolve_ignore_news(ignore_news):
        return None
    tasks = [fetch_news(symbol, limit=limit)] if _normalize_ticker(symbol) else []
    tasks.append(fetch_news(None, limit=limit))
    results = await asyncio.gather(*tasks)
    cached = {(r["ticker"] or None): r for r in results}
    return news_context(symbol, ignore_news=False, limit=limit, max_items=max_items, max_chars=max_chars,
                        fetch=lambda ticker, limit: cached[_normalize_ticker(ticker)])
