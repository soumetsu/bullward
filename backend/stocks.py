"""US listing lookup and read-only inspector quotes."""

import csv
from functools import lru_cache
from http.client import HTTPException
from math import isfinite
import re
from threading import Lock
from time import monotonic
from urllib.request import urlopen

from .webull import SNAPSHOTS, WebullError, _market_request, normalize_snapshot

DIRECTORY = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqtraded.txt"
ALIASES = {"GOOG": "google", "GOOGL": "google", "META": "facebook"}
_listings = {}
_refresh_at = 0
_lock = Lock()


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
