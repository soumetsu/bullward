"""US listing lookup and read-only inspector quotes."""

import csv
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from http.client import HTTPException
from math import isfinite
import re
from threading import Lock
from time import monotonic
from urllib.request import urlopen

from . import data_source
from .overview import market_session
from .timeframes import EASTERN, session_bounds
from .webull import MAX_BATCH_SIZE, SNAPSHOTS, WebullError, _market_request, normalize_snapshot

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
TAPE_MAX = 40     # symbols per ticker tape request
TAPE_TTL = 3.0    # one shared result per symbol set, so many open tabs cost one upstream call (seconds)
_tape_cache = {}  # tuple of symbols -> (expires_at, result)
_tape_lock = Lock()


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


def extended_trade(regular, price, stamp, now, delayed=False):
    """A closing print can land a fraction of a second after the bell."""
    if not regular or not _finite(price) or price <= 0 or not _finite(stamp):
        return None
    if not regular.get("time") or not regular.get("previous") or not regular.get("price"):
        return None
    if stamp <= regular["time"] or stamp > now.timestamp() * 1000 or market_session(now) == "RTH":
        return None
    when = datetime.fromtimestamp(stamp / 1000, UTC)
    base = datetime.fromtimestamp(regular["time"] / 1000, UTC)
    bounds = session_bounds(base.astimezone(EASTERN).date())
    if not bounds or not bounds[0] <= base < bounds[1] + timedelta(minutes=1) or when <= bounds[1]:
        return None
    # Do not pair a stale snapshot with a later trading day's move.
    day = now.astimezone(EASTERN).date()
    for _ in range(10):
        session = session_bounds(day)
        if session and session[1] <= now:
            if session != bounds:
                return None
            break
        day -= timedelta(days=1)
    else:
        return None
    phase = market_session(when)
    if phase not in ("PRE", "ATH", "OVN"):
        return None
    return dict(price=price, previous=regular["price"], time=stamp, session=phase,
                source="schwab", delayed=delayed)


def _ranges(level_one, row):
    """{day, year: [low, high]} of a quote. The day comes from Webull's snapshot when it says one, because the price beside
    it does too, else from Schwab. Only Schwab knows the year. Unknown pairs are left out (Schwab reports 0 before the open)."""
    found = (level_one or {}).get("ranges") or {}
    pairs = [("day", found.get("day")), ("year", found.get("year"))]
    try:
        pairs.append(("day", (float((row or {}).get("low") or 0), float((row or {}).get("high") or 0))))
    except (TypeError, ValueError):
        pass
    return {key: list(pair) for key, pair in pairs
            if pair and all(_finite(value) for value in pair) and 0 < pair[0] <= pair[1]}


def details(symbol, paper):
    result = dict(symbol=symbol, name=listings().get(symbol), quote=None)
    row = None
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
    if not paper and level_one and result["quote"] and result["quote"].get("previous"):
        extra = extended_trade(result["quote"], fields["last"], level_one.get("trade_time_ms"),
                               datetime.now(UTC), fields["delayed"])
        if extra:
            result["quote"]["extended"] = extra
    if not paper and result["quote"] and (ranges := _ranges(level_one, row)):
        result["quote"]["ranges"] = ranges
    return result


def _change(last, previous):
    if not (_finite(last) and _finite(previous)) or last <= 0 or previous <= 0:
        return None, None
    change = last - previous
    return round(change, 4), round(change / previous * 100, 4)


def _schwab_tape(symbols):
    """One batched Schwab quote call for the tape; {} when Schwab cannot serve (never raises)."""
    try:
        resolver = data_source.get_resolver()
        if resolver.choose().source != data_source.SCHWAB:
            return {}
        from . import schwab
        try:
            rows = resolver.run_sync(lambda: schwab.get_client().quotes(list(symbols)), timeout=L1_TIMEOUT)
        except Exception as error:
            resolver.note_failure(error)
            return {}
        resolver.note_success()
    except Exception:
        return {}
    items = {}
    for symbol in symbols:
        row = rows.get(symbol) if isinstance(rows, dict) else None
        if not isinstance(row, dict) or not _finite(row.get("last")) or row["last"] <= 0:
            continue
        change, percent = _change(row["last"], row.get("close"))
        if change is None and _finite(row.get("net_change")):
            change, percent = row["net_change"], row.get("net_percent") if _finite(row.get("net_percent")) else None
        items[symbol] = dict(symbol=symbol, last=row["last"], previous=row.get("close") if _finite(row.get("close")) else None,
                             change=change, percent=percent, time=row.get("trade_time_ms") or row.get("quote_time_ms"),
                             trade_time_ms=row.get("trade_time_ms"), delayed=bool(row.get("delayed")), source="schwab")
    return items


TAPE_BAD_TTL = 600.0  # an unknown symbol fails a whole Webull batch; skip it for ten minutes (seconds)
_tape_bad = {}        # symbol -> expires_at


def _snapshot_rows(batch):
    try:
        return _market_request(SNAPSHOTS, {"category": "US_STOCK", "symbols": ",".join(batch)})
    except (WebullError, ValueError, TypeError, OverflowError, OSError):
        return None


def _webull_tape(symbols):
    """Webull snapshot fallback for symbols Schwab did not return. A failed batch is retried one
    symbol at a time so one unknown ticker cannot blank the tape; unknown tickers are remembered."""
    now = monotonic()
    with _tape_lock:
        for key in [key for key, expires in _tape_bad.items() if expires <= now]:
            del _tape_bad[key]
        symbols = [symbol for symbol in symbols if symbol not in _tape_bad]
    items = {}
    for start in range(0, len(symbols), MAX_BATCH_SIZE):
        batch = symbols[start:start + MAX_BATCH_SIZE]
        rows = _snapshot_rows(batch)
        if rows is None and len(batch) > 1:
            rows, failed = [], []
            for symbol in batch:
                single = _snapshot_rows([symbol])
                if single is None:
                    failed.append(symbol)
                else:
                    rows.extend(single if isinstance(single, list) else [])
            if rows:  # Webull answered for others, so these tickers are unknown rather than an outage
                with _tape_lock:
                    _tape_bad.update({symbol: monotonic() + TAPE_BAD_TTL for symbol in failed})
        if not rows:
            continue
        for symbol in batch:
            try:
                trade = normalize_snapshot(rows, symbol)
                row = next(item for item in rows if isinstance(item, dict) and item.get("symbol") == symbol)
                previous = float(row.get("pre_close") or 0)
            except (WebullError, StopIteration, ValueError, TypeError, OverflowError):
                continue
            change, percent = _change(trade["price"], previous)
            items[symbol] = dict(symbol=symbol, last=trade["price"], previous=previous if change is not None else None,
                                 change=change, percent=percent, time=trade["time"], delayed=False, source="webull")
    return items


def tape(symbols):
    """Last price and day change for the scrolling ticker tape, in the requested order.
    Schwab first in one batched call, Webull snapshots for the rest; missing symbols are omitted."""
    key = tuple(symbols)
    now = monotonic()
    with _tape_lock:
        cached = _tape_cache.get(key)
        if cached and now < cached[0]:
            return cached[1]
    items = _schwab_tape(key)
    missing = [symbol for symbol in key if symbol not in items]
    if missing:
        items.update(_webull_tape(missing))
    result = {"items": [items[symbol] for symbol in key if symbol in items]}
    with _tape_lock:
        for stale in [stale for stale, (expires, _) in _tape_cache.items() if expires <= now]:
            del _tape_cache[stale]
        _tape_cache[key] = (monotonic() + TAPE_TTL, result)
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
