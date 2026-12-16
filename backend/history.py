"""Deep price history for backtesting: Schwab pricehistory and Massive aggregates, cached and cross-checked.

Tier 2 / research only. Nothing here runs in the Tier 1 hot path and nothing here calls an LLM.

Bar shape shared by both sources (one dict per bar):
    {"symbol", "interval", "ts_ms", "open", "high", "low", "close", "volume", "vwap", "trades",
     "session", "source", "adjusted"}
  * ts_ms is the bar start in epoch milliseconds UTC. Daily bars are keyed to midnight US/Eastern of the
    session date for both sources (Schwab sends midnight US/Central, Massive midnight US/Eastern).
  * session is 'regular' when the bar overlaps the exchange's regular session (holidays and early closes from
    exchange_calendars), otherwise 'pre' (04:00 to the open), 'post' (the close to 20:00) or 'overnight'.
  * adjusted: Schwab bars are split-adjusted; Massive is requested with adjusted=true (split-adjusted).
  * Only complete bars are cached or returned; the still-forming bar is dropped.

Cache: history_bars and history_coverage (schema v5 in backend/database.py; no DDL here). Each fetched
range is recorded in history_coverage, so get_history() asks a provider only for the ranges it has not
answered yet. Ranges are half-open [start_ms, end_ms) on the bar start time.

Measured depth (live, AAPL, 2026-12-16), which decides how far back each source can serve:
    Schwab   1m: about 48 calendar days. 5m/10m/15m/30m: about 260 days. 1h: aggregated from 30m (no native
             hourly). 1d: back to 1985. One request returns the whole available depth; an earlier startDate is
             silently clamped, and the newest candle may still be forming.
    Massive  (configured plan) 1m/5m/1h/1d: about two years (MASSIVE_HISTORY_DAYS, default 730). Same-day
             intraday is not included (MASSIVE_SAME_DAY=1 lifts the clamp on a plan that has it).

Concurrency: SQLite work runs in worker threads (asyncio.to_thread) with short transactions; no lock or
transaction is ever held across a network await. Identical concurrent fetches are coalesced per event loop.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import sqlite3
import statistics
import threading
import time
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path

from . import massive_data, schwab
from .settings import setting
from .timeframes import EASTERN, session_bounds

log = logging.getLogger(__name__)

INTERVAL_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000, "1h": 3_600_000, "1d": 86_400_000}
INTERVALS = tuple(INTERVAL_MS)
SOURCES = ("schwab", "massive")
SOURCE_CHOICES = ("auto", "schwab", "massive", "both")
SESSIONS = ("regular", "pre", "post", "overnight")
DAY_MS = 86_400_000
# Bounded requests: maximum span per call by interval (calendar days).
MAX_SPAN_DAYS = {"1m": 800, "5m": 3000, "15m": 3000, "30m": 3000, "1h": 3000, "1d": 20000}
MAX_READ_BARS = 1_000_000
INTRADAY_SETTLE_MS = 120_000          # late prints: treat a minute bar as final two minutes after it ends
DAILY_SETTLE_MS = 3 * 3_600_000       # daily bars settle after the close
SCHWAB_FREQUENCY = {"1m": ("minute", 1), "5m": ("minute", 5), "15m": ("minute", 15), "30m": ("minute", 30),
                    "1h": ("minute", 30), "1d": ("daily", 1)}
SCHWAB_DEPTH_DAYS = {"1m": 48, "5m": 260, "15m": 260, "30m": 260, "1h": 260, "1d": 15000}  # measured, informational
SCHWAB_DEPTH_MARGIN_DAYS = 3        # treat a range as inside Schwab's depth only with this much slack
SCHWAB_DAILY_LAG_MS = 12 * 3_600_000  # Schwab daily candles are stamped up to a few hours after midnight ET
MASSIVE_HISTORY_DAYS = 730
DEFAULT_TOLERANCE_BPS = 5.0
DEFAULT_VOLUME_TOLERANCE_PCT = 25.0
SPIKE_PCT = {"1m": 2.0, "5m": 3.0, "15m": 4.0, "30m": 4.0, "1h": 5.0, "1d": 15.0}
MAX_LIST = 50
DEGRADED = ("unconfigured", "unauthorized", "not_entitled", "rate_limited", "error")


class HistoryError(ValueError):
    """Invalid request (bad symbol, interval, range or source)."""


# --------------------------------------------------------------------------- time helpers

def now_ms() -> int:
    return int(time.time() * 1000)


def to_ms(value, *, end: bool = False) -> int:
    """Epoch ms from int ms, datetime (naive = UTC), date (US/Eastern calendar day) or ISO string.

    A date as ``end`` means the end of that Eastern day (inclusive day), so date ranges cover whole days."""
    if isinstance(value, bool):
        raise HistoryError("Time must be a date, datetime, ISO string or epoch milliseconds.")
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value < 1e11:
            raise HistoryError("Epoch times must be milliseconds.")
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            if len(text) == 10:
                value = date.fromisoformat(text)
            else:
                value = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            raise HistoryError(f"Unreadable time {value!r}.") from None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return int(value.timestamp() * 1000)
    if isinstance(value, date):
        day = value + timedelta(days=1) if end else value
        return int(datetime.combine(day, dtime(0), EASTERN).timestamp() * 1000)
    raise HistoryError("Time must be a date, datetime, ISO string or epoch milliseconds.")


def _et(ts_ms: int) -> datetime:
    return datetime.fromtimestamp(ts_ms / 1000, UTC).astimezone(EASTERN)


def _midnight_et_ms(day: date) -> int:
    return int(datetime.combine(day, dtime(0), EASTERN).timestamp() * 1000)


def daily_key(provider_ts_ms: int) -> int:
    """Map a provider's daily bar time (midnight Central, Eastern, or a late-evening UTC stamp) to midnight ET."""
    return _midnight_et_ms(_et(provider_ts_ms + 12 * 3_600_000).date())


def _regular_bounds(day: date) -> tuple[int, int] | None:
    bounds = session_bounds(day)
    if bounds is not None:
        return int(bounds[0].timestamp() * 1000), int(bounds[1].timestamp() * 1000)
    if day.year < 1990 or day.year > 2200:  # calendar unavailable: plain weekday clock rule
        if day.weekday() >= 5:
            return None
        return (int(datetime.combine(day, dtime(9, 30), EASTERN).timestamp() * 1000),
                int(datetime.combine(day, dtime(16, 0), EASTERN).timestamp() * 1000))
    return None


def session_of(ts_ms: int, interval: str) -> str:
    """regular / pre / post / overnight for a bar starting at ts_ms (daily bars are always regular)."""
    if interval == "1d":
        return "regular"
    local = _et(ts_ms)
    bounds = _regular_bounds(local.date())
    if bounds is None:
        return "overnight"
    start, end = ts_ms, ts_ms + INTERVAL_MS[interval]
    if start < bounds[1] and end > bounds[0]:
        return "regular"
    clock = local.time()
    if dtime(4, 0) <= clock and start < bounds[0]:
        return "pre"
    if start >= bounds[1] and clock < dtime(20, 0):
        return "post"
    return "overnight"


def completion_cutoff(interval: str, now: int) -> int:
    """Bars that start before this time are complete (final) as of ``now``."""
    if interval == "1d":
        today = _et(now).date()
        bounds = _regular_bounds(today)
        closed = bounds is None or now >= bounds[1] + DAILY_SETTLE_MS
        return _midnight_et_ms(today + timedelta(days=1)) if closed else _midnight_et_ms(today)
    step = INTERVAL_MS[interval]
    return ((now - INTRADAY_SETTLE_MS) // step) * step


def _align(start: int, end: int, interval: str) -> tuple[int, int]:
    if interval == "1d":  # whole Eastern days: daily bars are keyed to midnight ET
        lo = _midnight_et_ms(_et(start).date())
        hi_day = _et(end).date()
        hi = _midnight_et_ms(hi_day)
        return lo, hi if hi >= end else _midnight_et_ms(hi_day + timedelta(days=1))
    step = INTERVAL_MS[interval]
    return (start // step) * step, -((-end) // step) * step


# --------------------------------------------------------------------------- normalization

def _bar(symbol, interval, ts, o, h, l, c, v, source, adjusted, vwap=None, trades=None) -> dict:
    return {"symbol": symbol, "interval": interval, "ts_ms": int(ts), "open": float(o), "high": float(h),
            "low": float(l), "close": float(c), "volume": float(v or 0), "vwap": vwap, "trades": trades,
            "session": session_of(int(ts), interval), "source": source, "adjusted": bool(adjusted)}


def normalize_schwab(symbol: str, interval: str, candles: list[dict]) -> list[dict]:
    """Schwab pricehistory candles (already validated by schwab.normalize_price_history) to shared bars."""
    symbol = symbol.upper()
    if interval == "1h":
        return aggregate(normalize_schwab(symbol, "30m", candles), "1h")
    out = {}
    for c in candles:
        ts = daily_key(c["datetime"]) if interval == "1d" else c["datetime"]
        out[ts] = _bar(symbol, interval, ts, c["open"], c["high"], c["low"], c["close"], c["volume"], "schwab", True)
    return [out[k] for k in sorted(out)]


def normalize_massive(symbol: str, interval: str, results: list[dict], *, adjusted: bool = True) -> list[dict]:
    """Massive aggregate rows (already validated by massive_data.normalize_results) to shared bars."""
    symbol = symbol.upper()
    out = {}
    for r in results:
        ts = daily_key(r["t"]) if interval == "1d" else r["t"]
        out[ts] = _bar(symbol, interval, ts, r["o"], r["h"], r["l"], r["c"], r["v"], "massive", adjusted,
                       vwap=r.get("vw"), trades=r.get("n"))
    return [out[k] for k in sorted(out)]


def aggregate(bars: list[dict], interval: str) -> list[dict]:
    """Roll smaller bars into clock-aligned ``interval`` buckets (UTC-aligned, which equals ET-aligned for hours)."""
    step = INTERVAL_MS[interval]
    buckets: dict[int, list[dict]] = {}
    for b in sorted(bars, key=lambda b: b["ts_ms"]):
        buckets.setdefault((b["ts_ms"] // step) * step, []).append(b)
    out = []
    for ts, group in sorted(buckets.items()):
        first = group[0]
        out.append(_bar(first["symbol"], interval, ts, first["open"], max(b["high"] for b in group),
                        min(b["low"] for b in group), group[-1]["close"], sum(b["volume"] for b in group),
                        first["source"], first["adjusted"]))
    return out


# --------------------------------------------------------------------------- SQLite cache (sync; call via to_thread)

def default_db_path() -> Path:
    from .observations import DEFAULT_DB_PATH
    return Path(os.environ.get("INVEST_OBSERVATIONS_DB", DEFAULT_DB_PATH))


def _connect(db_path) -> sqlite3.Connection:
    connection = sqlite3.connect(Path(db_path), timeout=30)
    connection.execute("PRAGMA busy_timeout = 30000")
    return connection


_UPSERT = """INSERT INTO history_bars
    (symbol, interval, ts_ms, source, open, high, low, close, volume, vwap, trades, session, adjusted, fetched_at_ms)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(symbol, interval, ts_ms, source) DO UPDATE SET
      open=excluded.open, high=excluded.high, low=excluded.low, close=excluded.close, volume=excluded.volume,
      vwap=excluded.vwap, trades=excluded.trades, session=excluded.session, adjusted=excluded.adjusted,
      fetched_at_ms=excluded.fetched_at_ms"""


def _rows(bars, fetched_at):
    return [(b["symbol"], b["interval"], b["ts_ms"], b["source"], b["open"], b["high"], b["low"], b["close"],
             b["volume"], b.get("vwap"), b.get("trades"), b["session"], int(bool(b["adjusted"])), fetched_at)
            for b in bars]


def _merge_coverage(connection, symbol, interval, source, start, end, fetched_at):
    rows = connection.execute(
        """SELECT start_ms, end_ms FROM history_coverage
           WHERE symbol=? AND interval=? AND source=? AND start_ms <= ? AND end_ms >= ?""",
        (symbol, interval, source, end, start)).fetchall()
    lo = min([start, *(r[0] for r in rows)])
    hi = max([end, *(r[1] for r in rows)])
    connection.executemany("DELETE FROM history_coverage WHERE symbol=? AND interval=? AND source=? AND start_ms=?",
                           [(symbol, interval, source, r[0]) for r in rows])
    connection.execute("INSERT INTO history_coverage VALUES (?, ?, ?, ?, ?, ?)",
                       (symbol, interval, source, lo, hi, fetched_at))


def store_fetch(db_path, symbol: str, interval: str, source: str, bars: list[dict],
                covered: tuple[int, int] | None, fetched_at: int) -> int:
    """Upsert bars and merge the answered range into coverage in one short write transaction."""
    with closing(_connect(db_path)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        try:
            if bars:
                connection.executemany(_UPSERT, _rows(bars, fetched_at))
            if covered and covered[1] > covered[0]:
                _merge_coverage(connection, symbol, interval, source, covered[0], covered[1], fetched_at)
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
    return len(bars)


def upsert_bars(db_path, bars: list[dict], fetched_at: int | None = None) -> int:
    """Idempotent upsert keyed by (symbol, interval, ts_ms, source)."""
    if not bars:
        return 0
    with closing(_connect(db_path)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.executemany(_UPSERT, _rows(bars, fetched_at or now_ms()))
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
    return len(bars)


def read_coverage(db_path, symbol: str, interval: str, source: str) -> list[tuple[int, int]]:
    with closing(_connect(db_path)) as connection:
        return [tuple(r) for r in connection.execute(
            """SELECT start_ms, end_ms FROM history_coverage WHERE symbol=? AND interval=? AND source=?
               ORDER BY start_ms""", (symbol, interval, source))]


def subtract_ranges(start: int, end: int, covered: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Parts of [start, end) not inside any covered range."""
    gaps, cursor = [], start
    for lo, hi in sorted(covered):
        if hi <= cursor or lo >= end:
            continue
        if lo > cursor:
            gaps.append((cursor, min(lo, end)))
        cursor = max(cursor, hi)
        if cursor >= end:
            break
    if cursor < end:
        gaps.append((cursor, end))
    return gaps


def missing_ranges(db_path, symbol: str, interval: str, source: str, start: int, end: int) -> list[tuple[int, int]]:
    return subtract_ranges(start, end, read_coverage(db_path, symbol, interval, source))


_COLUMNS = ("symbol", "interval", "ts_ms", "source", "open", "high", "low", "close", "volume", "vwap", "trades",
            "session", "adjusted")


def read_bars(db_path, symbol: str, interval: str, start: int, end: int, source: str | None = None,
              extended: bool = False, limit: int = MAX_READ_BARS) -> list[dict]:
    """Time-bounded indexed read of cached bars, oldest first."""
    sql = f"SELECT {', '.join(_COLUMNS)} FROM history_bars WHERE symbol=? AND interval=?"
    args: list = [symbol, interval]
    if source:
        sql += " AND source=?"
        args.append(source)
    sql += " AND ts_ms >= ? AND ts_ms < ?"
    args += [start, end]
    if not extended:
        sql += " AND session='regular'"
    sql += " ORDER BY ts_ms, source LIMIT ?"
    args.append(int(limit))
    with closing(_connect(db_path)) as connection:
        rows = connection.execute(sql, args).fetchall()
    out = []
    for row in rows:
        bar = dict(zip(_COLUMNS, row))
        bar["adjusted"] = bool(bar["adjusted"])
        out.append(bar)
    return out


# --------------------------------------------------------------------------- provider fetchers

def _schwab_status(exc: schwab.SchwabError, client) -> str:
    if exc.status == 401:
        return "unauthorized"
    if exc.status == 429:
        return "rate_limited"
    try:
        state = client.state()
    except Exception:  # noqa: BLE001 - status probe only
        state = ""
    if state == "unconfigured":
        return "unconfigured"
    if state in ("needs_login", "expired"):
        return "unauthorized"
    return "error"


async def fetch_schwab(symbol: str, interval: str, start: int, end: int, *, client=None) -> list[dict]:
    """Shared bars from Schwab pricehistory for [start, end). Raises schwab.SchwabError."""
    client = client or schwab.get_client()
    frequency_type, frequency = SCHWAB_FREQUENCY[interval]
    # Schwab stamps daily bars at midnight US/Central (after midnight ET), so a daily window must reach past
    # ``end`` to include the last day's candle; the keyed bars are filtered back to [start, end) below.
    request_end = end - 1 + (SCHWAB_DAILY_LAG_MS if interval == "1d" else 0)
    candles = await client.price_history(symbol, frequency_type=frequency_type, frequency=frequency,
                                         start_ms=start, end_ms=request_end, extended_hours=interval != "1d")
    bars = await asyncio.to_thread(normalize_schwab, symbol, interval, candles)
    return [b for b in bars if start <= b["ts_ms"] < end]


def _schwab_covered(interval: str, lo: int, hi: int, bars: list[dict], now: int) -> tuple[int, int] | None:
    """The part of [lo, hi) a Schwab answer really covers. Schwab silently clamps startDate to its depth, so a
    range reaching past the documented depth is covered only from the first returned bar; an empty answer
    covers nothing (it may be a clamp, an outage or a glitch, and is asked again next time)."""
    if not bars:
        return None
    depth_floor = now - max(0, SCHWAB_DEPTH_DAYS[interval] - SCHWAB_DEPTH_MARGIN_DAYS) * DAY_MS
    start = lo if lo >= depth_floor else max(lo, min(b["ts_ms"] for b in bars))
    return (start, hi) if hi > start else None


def massive_window(interval: str, start: int, end: int, now: int) -> tuple[int, int] | None:
    """Clamp a request to the plan's depth (MASSIVE_HISTORY_DAYS) and, for intraday, to before today (ET)."""
    try:
        days = int(setting("MASSIVE_HISTORY_DAYS") or MASSIVE_HISTORY_DAYS)
    except ValueError:
        days = MASSIVE_HISTORY_DAYS
    earliest = _midnight_et_ms(_et(now).date() - timedelta(days=max(1, days) - 1))
    lo = max(start, earliest)
    hi = end
    if interval != "1d" and setting("MASSIVE_SAME_DAY").lower() not in ("1", "true", "yes", "on"):
        hi = min(hi, _midnight_et_ms(_et(now).date()))
    return (lo, hi) if hi > lo else None


async def fetch_massive(symbol: str, interval: str, start: int, end: int, *, client=None) -> tuple[list[dict], dict]:
    """Shared bars from Massive aggregates for [start, end). Raises massive_data.MassiveError."""
    client = client or massive_data.get_client()
    body = await client.interval_aggregates(symbol, interval, start, end - 1, adjusted=True)
    bars = await asyncio.to_thread(normalize_massive, symbol, interval, body["results"])
    bars = [b for b in bars if start <= b["ts_ms"] < end]
    return bars, {"delayed": body.get("delayed", False), "pages": body.get("pages", 0),
                  "truncated": body.get("truncated", False)}


# --------------------------------------------------------------------------- bounded async API

_inflight_lock = threading.Lock()  # guards the dict only; never held across an await
_inflight: dict[tuple, tuple[asyncio.AbstractEventLoop, asyncio.Task]] = {}


async def _coalesced(key: tuple, factory):
    loop = asyncio.get_running_loop()
    with _inflight_lock:
        entry = _inflight.get(key)
        if entry is None or entry[0] is not loop or entry[1].done():
            entry = (loop, loop.create_task(factory()))
            _inflight[key] = entry
            entry[1].add_done_callback(lambda task, entry=entry: _forget(key, entry, task))
    return await asyncio.shield(entry[1])


def _forget(key: tuple, entry: tuple, task: asyncio.Task) -> None:
    """Drop a finished task from _inflight even when every caller was cancelled before it completed."""
    with _inflight_lock:
        if _inflight.get(key) is entry:
            _inflight.pop(key, None)
    if not task.cancelled():
        task.exception()  # mark retrieved: callers that are gone must not leave "never retrieved" warnings


async def _ensure_source(db_path, symbol, interval, source, start, end, now, refresh, clients) -> dict:
    """Fetch the missing parts of [start, end) for one source into the cache. Returns a status record."""
    record = {"status": "cached", "message": "", "fetched_ranges": [], "bars_fetched": 0, "requests": 0}
    cutoff = completion_cutoff(interval, now)
    want_end = min(end, cutoff)
    if want_end <= start:
        record["message"] = "No complete bars in the requested window yet."
        return record
    if refresh:
        gaps = [(start, want_end)]
    else:
        gaps = await asyncio.to_thread(missing_ranges, db_path, symbol, interval, source, start, want_end)
    gaps = [_align(lo, hi, interval) for lo, hi in gaps]
    gaps = [(lo, min(hi, cutoff)) for lo, hi in gaps if min(hi, cutoff) > lo]
    if not gaps:
        return record
    if source == "schwab":
        client = clients.get("schwab") or schwab.get_client()
        state = client.state()
        if state not in ("ok", "expiring"):
            status = "unconfigured" if state == "unconfigured" else "unauthorized"
            text = {"unconfigured": "Schwab is not configured.", "needs_login": "Schwab login required.",
                    "expired": "Schwab login expired; log in again (weekly)."}.get(state, "Schwab is unavailable.")
            return {**record, "status": status, "message": text}
    else:
        client = clients.get("massive") or massive_data.get_client()
    notes = []
    for lo, hi in gaps:
        covered = (lo, hi)
        try:
            if source == "schwab":
                record["requests"] += 1
                bars = await fetch_schwab(symbol, interval, lo, hi, client=client)
                covered = _schwab_covered(interval, lo, hi, bars, now)
                if covered is None:
                    notes.append("Schwab returned no bars for part of the range; it will be asked again")
                elif covered[0] > lo:
                    notes.append("Schwab history does not reach the start (depth); only the returned span is cached")
            else:
                window = massive_window(interval, lo, hi, now)
                if window is None:
                    notes.append("part of the range is outside the Massive plan (depth or same-day)")
                    continue
                if window != (lo, hi):
                    notes.append("range clamped to the Massive plan (depth or same-day)")
                covered = window
                record["requests"] += 1
                bars, meta = await fetch_massive(symbol, interval, window[0], window[1], client=client)
                record["delayed"] = record.get("delayed", False) or meta["delayed"]
                if meta["truncated"]:
                    notes.append("pagination stopped at the page cap; coverage not recorded")
                    covered = None
        except schwab.SchwabError as exc:
            record.update(status=_schwab_status(exc, client), message=str(exc))
            break
        except massive_data.MassiveError as exc:
            record.update(status=exc.status, message=str(exc))
            break
        fetched_at = now_ms()
        await asyncio.to_thread(store_fetch, db_path, symbol, interval, source, bars, covered, fetched_at)
        record["bars_fetched"] += len(bars)
        if covered:
            record["fetched_ranges"].append([covered[0], covered[1]])
    if record["status"] == "cached" and record["requests"]:
        record["status"] = "ok"
    if record["status"] == "cached" and notes:
        record["status"] = "not_entitled"
    if notes and not record["message"]:
        record["message"] = "; ".join(dict.fromkeys(notes)) + "."
    return record


def _validate(symbol, interval, start, end, source) -> tuple[str, int, int]:
    symbol = (symbol or "").strip().upper()
    if (not symbol or len(symbol) > 12 or not (symbol[0].isascii() and symbol[0].isalnum())
            or not all((ch.isascii() and ch.isalnum()) or ch in ".-" for ch in symbol)):
        raise HistoryError("Invalid symbol.")
    if interval not in INTERVAL_MS:
        raise HistoryError(f"Interval must be one of {', '.join(INTERVALS)}.")
    if source not in SOURCE_CHOICES:
        raise HistoryError(f"Source must be one of {', '.join(SOURCE_CHOICES)}.")
    start_ms, end_ms = to_ms(start), to_ms(end, end=True)
    if end_ms <= start_ms:
        raise HistoryError("End must be after start.")
    if end_ms - start_ms > MAX_SPAN_DAYS[interval] * DAY_MS:
        raise HistoryError(f"{interval} history is limited to {MAX_SPAN_DAYS[interval]} days per request.")
    return symbol, start_ms, end_ms


async def get_history(symbol: str, interval: str, start, end, source: str = "auto", *, db_path=None,
                      extended: bool = False, refresh: bool = False, now: int | None = None,
                      schwab_client=None, massive_client=None) -> dict:
    """Cached, gap-filling history. Never blocks the event loop; degrades to a status instead of raising.

    source: 'schwab' or 'massive' (that source only), 'both' (each source, for cross-checks), or 'auto'
    (Schwab first; Massive when Schwab is unavailable or cannot reach back to ``start``). Raises HistoryError
    only for invalid input. Returns:
        {"symbol", "interval", "start_ms", "end_ms", "extended", "requested_source", "used_source",
         "status": "ok"|"partial"|"unavailable", "message", "sources": {name: status record},
         "bars": [...], "bars_by_source": {name: [...]}}"""
    symbol, start_ms, end_ms = _validate(symbol, interval, start, end, source)
    db_path = Path(db_path) if db_path else default_db_path()
    now = now if now is not None else now_ms()
    clients = {"schwab": schwab_client, "massive": massive_client}

    async def ensure(name):
        key = (str(db_path), symbol, interval, name, start_ms, end_ms, refresh)
        return await _coalesced(key, lambda: _ensure_source(db_path, symbol, interval, name, start_ms, end_ms,
                                                            now, refresh, clients))

    async def read(name):
        return await asyncio.to_thread(read_bars, db_path, symbol, interval, start_ms, end_ms, name, extended)

    statuses: dict[str, dict] = {}
    by_source: dict[str, list[dict]] = {}
    if source in ("schwab", "massive"):
        names = [source]
    elif source == "both":
        names = list(SOURCES)
    else:
        names = ["schwab"]
    results = await asyncio.gather(*(ensure(n) for n in names))
    for name, record in zip(names, results):
        statuses[name] = record
        by_source[name] = await read(name)

    used = names[0] if source != "both" else None
    note = ""
    if source == "auto":
        bars = by_source["schwab"]
        shallow = bars and bars[0]["ts_ms"] > start_ms + max(3 * DAY_MS, 5 * INTERVAL_MS[interval])
        if not bars or shallow:
            statuses["massive"] = await ensure("massive")
            by_source["massive"] = await read("massive")
            if len(by_source["massive"]) > len(bars):
                used = "massive"
                note = ("Schwab is unavailable; using Massive." if not bars else
                        "Schwab history does not reach the start; using Massive, which has more bars.")
    if source == "both":
        preferred = max(SOURCES, key=lambda n: (len(by_source.get(n, [])), n == "schwab"))
        used = preferred if by_source.get(preferred) else None
    bars = by_source.get(used, []) if used else []
    degraded = [n for n, r in statuses.items() if r["status"] in DEGRADED]
    if not bars and all(r["status"] in DEGRADED for r in statuses.values()):
        overall = "unavailable"
    elif degraded:
        overall = "partial"
    else:
        overall = "ok"
    messages = [note] + [f"{n}: {r['message']}" for n, r in statuses.items() if r.get("message")]
    return {"symbol": symbol, "interval": interval, "start_ms": start_ms, "end_ms": end_ms, "extended": extended,
            "requested_source": source, "used_source": used if bars else None, "status": overall,
            "message": " ".join(m for m in messages if m).strip(), "sources": statuses,
            "bars": bars, "bars_by_source": by_source}


# --------------------------------------------------------------------------- cross-check

def _bps(a: float, b: float) -> float:
    mid = (abs(a) + abs(b)) / 2
    return abs(a - b) / mid * 10_000 if mid else 0.0


def _fmt_ts(ts_ms: int, interval: str) -> str:
    local = _et(ts_ms)
    return local.strftime("%Y-%m-%d") if interval == "1d" else local.strftime("%Y-%m-%d %H:%M ET")


def bar_problems(bars: list[dict], interval: str, spike_pct: float | None = None) -> dict[int, list[str]]:
    """Internal-consistency checks for one source: impossible OHLC, bad volume, and isolated price spikes."""
    spike = (spike_pct if spike_pct is not None else SPIKE_PCT[interval]) / 100
    problems: dict[int, list[str]] = {}
    for b in bars:
        reasons = []
        if min(b["open"], b["high"], b["low"], b["close"]) <= 0:
            reasons.append("nonpositive_price")
        if b["high"] < b["low"]:
            reasons.append("high_below_low")
        if not b["low"] <= b["open"] <= b["high"]:
            reasons.append("open_outside_range")
        if not b["low"] <= b["close"] <= b["high"]:
            reasons.append("close_outside_range")
        if b["volume"] < 0:
            reasons.append("negative_volume")
        if b["volume"] == 0 and b["session"] == "regular":
            reasons.append("zero_volume_regular")
        if reasons:
            problems[b["ts_ms"]] = reasons
    for prev, cur, nxt in zip(bars, bars[1:], bars[2:]):
        if prev["close"] <= 0:
            continue
        jump = cur["close"] / prev["close"] - 1
        back = nxt["close"] / prev["close"] - 1
        if abs(jump) > spike and abs(back) < spike / 2:
            problems.setdefault(cur["ts_ms"], []).append("isolated_spike")
    return problems


def compare_bars(schwab_bars: list[dict], massive_bars: list[dict], interval: str, *,
                 tolerance_bps: float = DEFAULT_TOLERANCE_BPS,
                 volume_tolerance_pct: float = DEFAULT_VOLUME_TOLERANCE_PCT,
                 spike_pct: float | None = None) -> dict:
    """Per-bar comparison of the two sources. Pure function; returns a structured report plus a summary."""
    s_map = {b["ts_ms"]: b for b in schwab_bars}
    m_map = {b["ts_ms"]: b for b in massive_bars}
    common = sorted(s_map.keys() & m_map.keys())
    only_s = sorted(s_map.keys() - m_map.keys())
    only_m = sorted(m_map.keys() - s_map.keys())

    mismatches, all_bps = [], []
    large = 10 * tolerance_bps
    flagged: dict[tuple[str, int], list[str]] = {}
    for ts in common:
        s, m = s_map[ts], m_map[ts]
        worst = 0.0
        for field in ("open", "high", "low", "close"):
            diff = _bps(s[field], m[field])
            all_bps.append(diff)
            worst = max(worst, diff)
            if diff > tolerance_bps:
                mismatches.append({"ts_ms": ts, "time": _fmt_ts(ts, interval), "field": field,
                                   "schwab": s[field], "massive": m[field], "diff_bps": round(diff, 2)})
        if worst > large:
            for name in ("schwab", "massive"):
                flagged.setdefault((name, ts), []).append("large_disagreement")

    volume_diffs, ratios = [], []
    for ts in common:
        sv, mv = s_map[ts]["volume"], m_map[ts]["volume"]
        if sv > 0 and mv > 0:
            ratios.append(sv / mv)
        base = max(sv, mv)
        pct = abs(sv - mv) / base * 100 if base else 0.0
        if pct > volume_tolerance_pct:
            volume_diffs.append({"ts_ms": ts, "time": _fmt_ts(ts, interval), "schwab": sv, "massive": mv,
                                 "diff_pct": round(pct, 1)})

    for name, bars in (("schwab", schwab_bars), ("massive", massive_bars)):
        for ts, reasons in bar_problems(bars, interval, spike_pct).items():
            flagged.setdefault((name, ts), []).extend(reasons)
    suspects = [{"source": name, "ts_ms": ts, "time": _fmt_ts(ts, interval), "reasons": reasons}
                for (name, ts), reasons in sorted(flagged.items(), key=lambda item: (item[0][1], item[0][0]))]

    def sessions(bars):
        counts = dict.fromkeys(SESSIONS, 0)
        for b in bars:
            counts[b["session"]] = counts.get(b["session"], 0) + 1
        return counts

    def by_session(keys, bars_map):
        counts = dict.fromkeys(SESSIONS, 0)
        for ts in keys:
            counts[bars_map[ts]["session"]] += 1
        return counts

    s_sessions, m_sessions = sessions(schwab_bars), sessions(massive_bars)
    session_notes = []
    for session in ("pre", "post", "overnight"):
        if s_sessions[session] and not m_sessions[session]:
            session_notes.append(f"only Schwab has {session} bars")
        elif m_sessions[session] and not s_sessions[session]:
            session_notes.append(f"only Massive has {session} bars")

    mismatch_bars = len({m["ts_ms"] for m in mismatches})
    union = len(s_map.keys() | m_map.keys())
    missing_rate = (len(only_s) + len(only_m)) / union if union else 0.0
    mismatch_rate = mismatch_bars / len(common) if common else 0.0
    if not schwab_bars or not massive_bars:
        verdict = "insufficient_data"
    elif mismatch_rate > 0.02 or missing_rate > 0.05:
        verdict = "disagree"
    elif mismatches or only_s or only_m or suspects or volume_diffs:
        verdict = "minor_differences"
    else:
        verdict = "agree"

    worst = max(mismatches, key=lambda m: m["diff_bps"]) if mismatches else None
    report = {
        "interval": interval, "tolerance_bps": tolerance_bps, "volume_tolerance_pct": volume_tolerance_pct,
        "counts": {"schwab": len(schwab_bars), "massive": len(massive_bars), "matched": len(common),
                   "missing_in_schwab": len(only_m), "missing_in_massive": len(only_s),
                   "ohlc_mismatches": len(mismatches), "ohlc_mismatch_bars": mismatch_bars,
                   "volume_differences": len(volume_diffs), "suspect_bars": len(suspects)},
        "missing_in_schwab": {"by_session": by_session(only_m, m_map),
                              "times": [_fmt_ts(t, interval) for t in only_m[:MAX_LIST]], "ts_ms": only_m[:MAX_LIST]},
        "missing_in_massive": {"by_session": by_session(only_s, s_map),
                               "times": [_fmt_ts(t, interval) for t in only_s[:MAX_LIST]], "ts_ms": only_s[:MAX_LIST]},
        "ohlc_mismatches": sorted(mismatches, key=lambda m: -m["diff_bps"])[:MAX_LIST],
        "ohlc_bps": {"median": round(statistics.median(all_bps), 3) if all_bps else None,
                     "max": round(max(all_bps), 3) if all_bps else None},
        "volume": {"median_ratio_schwab_to_massive": round(statistics.median(ratios), 4) if ratios else None,
                   "differences": sorted(volume_diffs, key=lambda v: -v["diff_pct"])[:MAX_LIST]},
        "sessions": {"schwab": s_sessions, "massive": m_sessions, "notes": session_notes},
        "suspect_bars": suspects[:MAX_LIST],
        "verdict": verdict,
    }
    report["summary"] = _summary(report, worst, interval)
    return report


def _n(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _summary(report: dict, worst: dict | None, interval: str) -> str:
    c = report["counts"]
    if report["verdict"] == "insufficient_data":
        missing = "Schwab" if not c["schwab"] else "Massive"
        return (f"Cannot cross-check {interval} bars: {missing} returned no bars for this window "
                f"(Schwab {c['schwab']}, Massive {c['massive']}).")
    parts = [f"Schwab {_n(c['schwab'], 'bar')}, Massive {_n(c['massive'], 'bar')}, {c['matched']} matched."]
    if c["missing_in_massive"] or c["missing_in_schwab"]:
        parts.append(f"{_n(c['missing_in_massive'], 'bar')} missing from Massive and {c['missing_in_schwab']} "
                     f"missing from Schwab.")
    else:
        parts.append("No missing bars on either side.")
    if c["ohlc_mismatches"]:
        verb = "disagrees" if c["ohlc_mismatch_bars"] == 1 else "disagree"
        parts.append(f"{_n(c['ohlc_mismatch_bars'], 'bar')} {verb} on price by more than "
                     f"{report['tolerance_bps']:g} bps (worst {worst['diff_bps']:g} bps on the {worst['field']} "
                     f"at {worst['time']}).")
    else:
        parts.append(f"All matched prices agree within {report['tolerance_bps']:g} bps.")
    ratio = report["volume"]["median_ratio_schwab_to_massive"]
    if ratio is not None:
        parts.append(f"Volume: Schwab is typically {ratio:.2f}x Massive; {_n(c['volume_differences'], 'bar')} differ "
                     f"by more than {report['volume_tolerance_pct']:g}%.")
    if report["sessions"]["notes"]:
        parts.append("Sessions: " + "; ".join(report["sessions"]["notes"]) + ".")
    if c["suspect_bars"]:
        parts.append(f"{_n(c['suspect_bars'], 'suspect bar')} flagged for review.")
    verdict = {"agree": "the sources agree", "minor_differences": "minor differences only",
               "disagree": "the sources disagree; check the flagged bars before trusting a backtest"}
    parts.append(f"Verdict: {verdict[report['verdict']]}.")
    return " ".join(parts)


async def compare_sources(symbol: str, interval: str, start, end, *, db_path=None, extended: bool = False,
                          tolerance_bps: float = DEFAULT_TOLERANCE_BPS,
                          volume_tolerance_pct: float = DEFAULT_VOLUME_TOLERANCE_PCT,
                          spike_pct: float | None = None, now: int | None = None,
                          schwab_client=None, massive_client=None) -> dict:
    """Fetch (gap-filling) both sources and cross-check them bar by bar. Never raises for provider failures."""
    history = await get_history(symbol, interval, start, end, "both", db_path=db_path, extended=extended,
                                now=now, schwab_client=schwab_client, massive_client=massive_client)
    report = await asyncio.to_thread(
        compare_bars, history["bars_by_source"].get("schwab", []), history["bars_by_source"].get("massive", []),
        interval, tolerance_bps=tolerance_bps, volume_tolerance_pct=volume_tolerance_pct, spike_pct=spike_pct)
    statuses = {name: {k: v for k, v in record.items() if k in ("status", "message", "delayed")}
                for name, record in history["sources"].items()}
    label = f"{history['symbol']} {interval} {_fmt_ts(history['start_ms'], '1d')} to " \
            f"{_fmt_ts(history['end_ms'] - 1, '1d')} ({'all sessions' if extended else 'regular session'}): "
    degraded = [f"{n} is {r['status'].replace('_', ' ')}" for n, r in statuses.items() if r["status"] in DEGRADED]
    summary = label + report["summary"]
    if degraded:
        summary += " Note: " + "; ".join(degraded) + "."
    return {"symbol": history["symbol"], "start_ms": history["start_ms"], "end_ms": history["end_ms"],
            "extended": extended, "sources": statuses, **report, "summary": summary}
