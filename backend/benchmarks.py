"""Dashboard prices. Public daily observations stay separate from simulated fills."""

import csv
from datetime import UTC, date, datetime
from http.client import HTTPException
from math import isfinite
from threading import Lock
from time import monotonic
from urllib.request import urlopen

from .webull import WebullError, _market_request, normalize_snapshot


DAILY = (
    ("SP500", "S&P 500", "points"),
    ("NASDAQCOM", "Nasdaq Composite", "points"),
    ("DJIA", "Dow Jones Industrial Average", "points"),
    ("DCOILWTICO", "WTI crude oil", "USD/barrel"),
)
CRYPTO = (("BTCUSD", "Bitcoin", "CBBTCUSD"), ("ETHUSD", "Ether", "CBETHUSD"))
_cache = {}
_lock = Lock()


def daily_price(series):
    with urlopen("https://fred.stlouisfed.org/graph/fredgraph.csv?id=" + series, timeout=5) as response:
        lines = response.read(2_000_000).decode("utf-8-sig").splitlines()
    observations = []
    for row in csv.DictReader(lines):
        if row.get(series) in (None, "", "."):
            continue
        price = float(row[series])
        if isfinite(price):
            observations.append((date.fromisoformat(row["observation_date"]), price))
    if not observations:
        raise ValueError("Missing daily price")
    day, price = observations[-1]
    return dict(price=price, previous=observations[-2][1] if len(observations) > 1 else None,
                observed_at=day.isoformat(),
                history=[dict(day=d.isoformat(), price=p) for d, p in observations[-30:]])


def crypto_prices():
    rows = _market_request("/market-data/crypto/snapshots/list", {
        "category": "US_CRYPTO", "symbols": ",".join(symbol for symbol, _, _ in CRYPTO),
    })
    result = {}
    for symbol, _, _ in CRYPTO:
        try:
            quote = normalize_snapshot(rows, symbol)
            row = next(item for item in rows if isinstance(item, dict) and item.get("symbol") == symbol)
            previous = float(row.get("pre_close") or 0)
            result[symbol] = dict(price=quote["price"], previous=previous if isfinite(previous) and previous > 0 else None,
                                  observed_at=datetime.fromtimestamp(quote["time"] / 1000, UTC).isoformat())
        except (WebullError, ValueError, TypeError, OverflowError):
            continue
    return result


def cached(key, seconds, fetch):
    expires, value = _cache.get(key, (0, None))
    if monotonic() >= expires:
        try:
            value = fetch()
        except (WebullError, OSError, HTTPException, ValueError, KeyError, csv.Error):
            value = None
            seconds = 60
        _cache[key] = (monotonic() + seconds, value)
    return value


def benchmarks():
    with _lock:
        def daily(series, name, unit):
            quote = cached(series, 900, lambda: daily_price(series))
            return dict(name=name, unit=unit, source="FRED · daily", series=series, **(quote or {}))

        items = [daily(*entry) for entry in DAILY]
        crypto = cached("crypto", 30, crypto_prices) or {}
        for symbol, name, fallback in CRYPTO:
            history_quote = daily(fallback, name, "USD")
            if symbol in crypto:
                items.append(dict(name=name, unit="USD", source="Webull", **crypto[symbol],
                                  history=history_quote.get("history", [])))
            else:
                items.append(history_quote)
        return items
