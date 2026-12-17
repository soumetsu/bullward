"""US listing lookup and read-only inspector quotes."""

import csv
from functools import lru_cache
from http.client import HTTPException
from math import isfinite
import re
from threading import Lock
from time import monotonic
from urllib.request import urlopen

from . import data_source
from .webull import SNAPSHOTS, WebullError, _market_request, normalize_snapshot

DIRECTORY = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqtraded.txt"
ALIASES = {"GOOG": "google", "GOOGL": "google", "META": "facebook"}
_listings = {}
_refresh_at = 0
_lock = Lock()
L1_TIMEOUT = 2.0  # hard cap on the one Schwab call per details request (seconds)
L1_TTL = 1.0      # per-symbol cache so UI polling does not hammer Schwab (seconds)
L1_FIELDS = ("bid", "ask", "bid_size", "ask_size", "last", "quote_time_ms", "recv_ts_ms")
_l1_cache = {}    # symbol -> (expires_at, level one row or None)
_l1_lock = Lock()


def read_listings():
    with urlopen(DIRECTORY, timeout=6) as response:
        lines = response.read(6_000_000).decode("utf-8-sig").splitlines()
    listings = {}
    for row in csv.DictReader(lines, delimiter="|"):
        symbol = row["Symbol"]
        if row["Test Issue"] != "N" or not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,15}", symbol):
            continue
        name = re.sub(r"(?: -)? Common Stock$", "", row["Security Name"], flags=re.I)
        listings[symbol] = name
    return listings


def listings():
    global _listings, _refresh_at
    with _lock:
        if monotonic() >= _refresh_at:
            try:
                fresh = read_listings()
                if not fresh:
                    raise ValueError("Empty listing directory")
                _listings = fresh
                _refresh_at = monotonic() + 21600
            except (OSError, HTTPException, ValueError, KeyError, csv.Error):
                _refresh_at = monotonic() + 60
        return _listings


def search(query):
    needle = " ".join(query.lower().split())
    directory = listings()
    matches = []
    for symbol, name in directory.items():
        ticker = symbol.lower()
        title = name.lower()
        alias = ALIASES.get(symbol, "")
        if not needle or not (ticker.startswith(needle) or needle in title or alias.startswith(needle)):
            continue
        rank = (ticker != needle, not alias.startswith(needle), not title.startswith(needle),
                not ticker.startswith(needle), len(symbol), symbol)
        matches.append((rank, symbol, name))
    return {"available": bool(directory), "items": [
        {"symbol": symbol, "name": name} for _, symbol, name in sorted(matches)[:8]
    ]}


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def _fetch_level_one(symbol):
    """One Schwab Level 1 call on the app loop via the shared sync bridge; None when Schwab cannot serve.
    Never raises: errors only feed the resolver cooldown (reason codes, never tokens or bodies)."""
    try:
        resolver = data_source.get_resolver()
        if resolver.choose().source != data_source.SCHWAB:
            return None
        from . import schwab
        try:
            rows = resolver.run_sync(lambda: schwab.get_client().level_one_quotes([symbol]), timeout=L1_TIMEOUT)
        except Exception as error:
            resolver.note_failure(error)
            return None
        row = rows.get(symbol) if isinstance(rows, dict) else None
        if not isinstance(row, dict):
            return None
        resolver.note_success()
        return row
    except Exception:
        return None


def _level_one(symbol):
    now = monotonic()
    with _l1_lock:
        cached = _l1_cache.get(symbol)
        if cached and now < cached[0]:
            return cached[1]
    row = _fetch_level_one(symbol)
    with _l1_lock:
        for key in [key for key, (expires, _) in _l1_cache.items() if expires <= now]:
            del _l1_cache[key]
        _l1_cache[symbol] = (monotonic() + L1_TTL, row)
    return row


def _l1_fields(row):
    """Schwab Level 1 row -> quote keys. delayed and quote_time_ms pass through untouched."""
    fields = {key: row.get(key) for key in L1_FIELDS}
    for key, value in fields.items():
        if isinstance(value, float) and not isfinite(value):
            fields[key] = None  # keep the response JSON-safe; never invent a value
    fields.update(delayed=bool(row.get("delayed")), source="schwab")
    bid, ask = fields["bid"], fields["ask"]
    if _finite(bid) and _finite(ask) and 0 < bid < ask:
        spread = ask - bid
        fields.update(spread=round(spread, 6), spread_bps=round(spread / ((bid + ask) / 2) * 10_000, 3))
    return fields


def details(symbol, paper):
    result = dict(symbol=symbol, name=listings().get(symbol), quote=None)
    try:
        rows = _market_request(SNAPSHOTS, {"category": "US_STOCK", "symbols": symbol}, paper=paper)
        trade = normalize_snapshot(rows, symbol)
        row = next(item for item in rows if isinstance(item, dict) and item.get("symbol") == symbol)
        previous = float(row.get("pre_close") or 0)
        if isfinite(previous) and previous > 0:
            result["quote"] = dict(price=trade["price"], previous=previous, time=trade["time"])
    except (WebullError, ValueError, TypeError, OverflowError):
        pass
    level_one = _level_one(symbol)
    if level_one is not None:
        fields = _l1_fields(level_one)
        if result["quote"] is not None:
            result["quote"].update(fields)
        elif _finite(fields["last"]) and fields["last"] > 0:
            # Webull failed: Schwab has no previous close, so previous is omitted rather than invented.
            stamp = level_one.get("trade_time_ms") or fields["quote_time_ms"] or fields["recv_ts_ms"]
            result["quote"] = dict(price=fields["last"], time=stamp, **fields)
    elif result["quote"] is not None:
        result["quote"]["source"] = "webull"
    return result


@lru_cache(maxsize=256)
def logo(symbol):
    try:
        with urlopen(f"https://images.financialmodelingprep.com/symbol/{symbol}.png", timeout=4) as response:
            data = response.read(512001)
        if len(data) <= 512000 and data.startswith(b"\x89PNG\r\n\x1a\n"):
            return data
    except (OSError, HTTPException):
        pass
    return None
