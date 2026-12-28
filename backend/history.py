"""Deep price history for backtesting: Schwab pricehistory, cached and validated.

Price history is Schwab only. (Massive is used for news; its aggregates are no longer a price source. Older
caches may still hold rows with source 'massive' because the v5 table allows it; nothing reads or writes them.)
Tier 2 / research only. Nothing here runs in the Tier 1 hot path and nothing here calls an LLM.

Bar shape (one dict per bar):
    {"symbol", "interval", "ts_ms", "open", "high", "low", "close", "volume", "vwap", "trades",
     "session", "source", "adjusted"}
  * ts_ms is the bar start in epoch milliseconds UTC. Daily bars are keyed to midnight US/Eastern of the
    session date (Schwab sends midnight US/Central).
  * session is 'regular' when the bar overlaps the exchange's regular session (holidays and early closes from
    exchange_calendars), otherwise 'pre' (04:00 to the open), 'post' (the close to 20:00) or 'overnight'.
  * adjusted: Schwab bars are split-adjusted.
  * Only complete bars are cached or returned; the still-forming bar is dropped.

Cache: history_bars and history_coverage (schema v5 in backend/database.py; no DDL here). Each fetched
range is recorded in history_coverage, so get_history() asks Schwab only for the ranges it has not
answered yet. Ranges are half-open [start_ms, end_ms) on the bar start time.

Measured depth (live, AAPL, 2026-12-16):
    Schwab   1m: about 48 calendar days. 5m/10m/15m/30m: about 260 days. 1h: no native hourly; built from cached
             30m bars, anchored to the session open (``session_hours``). 1d: back to 1985. One request returns the whole available depth (a 12-year daily window
             is one request); an earlier startDate is silently clamped, and the newest candle may still be
             forming. Callers must not ask for more than this (backend/horizons.py validates lookbacks).

Validation (``validate_bars`` / ``check_history``) replaces the old Schwab-vs-Massive cross-check with checks
inside the one source: duplicate timestamps, impossible OHLC, bad volume, isolated spikes, bars off the
exchange calendar and missing sessions or regular-session bars against the exchange calendar.

Concurrency: SQLite work runs in worker threads (asyncio.to_thread) with short transactions; no lock or
transaction is ever held across a network await. Identical concurrent fetches are coalesced per event loop.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import sqlite3
import threading
import time
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path

from . import schwab
from .settings import setting
from .timeframes import EASTERN, session_bounds

log = logging.getLogger(__name__)

INTERVAL_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000, "1h": 3_600_000, "1d": 86_400_000}
INTERVALS = tuple(INTERVAL_MS)
SOURCES = ("schwab",)
SOURCE_CHOICES = ("auto", "schwab")   # 'auto' is kept for older callers and means Schwab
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
SPIKE_PCT = {"1m": 2.0, "5m": 3.0, "15m": 4.0, "30m": 4.0, "1h": 5.0, "1d": 15.0}
MAX_LIST = 50
DEGRADED = ("unconfigured", "unauthorized", "rate_limited", "error")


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
    """Schwab pricehistory candles (already validated by schwab.normalize_price_history) to shared bars.
    1h is built from 30m candles with ``session_hours`` (regular session, anchored to the open)."""
    symbol = symbol.upper()
    if interval == "1h":
        return session_hours(normalize_schwab(symbol, "30m", candles))
    out = {}
    for c in candles:
        ts = daily_key(c["datetime"]) if interval == "1d" else c["datetime"]
        out[ts] = _bar(symbol, interval, ts, c["open"], c["high"], c["low"], c["close"], c["volume"], "schwab", True)
    return [out[k] for k in sorted(out)]


HOUR_MS = 3_600_000
HALF_HOUR_MS = 1_800_000


def session_hours(bars_30m: list[dict]) -> list[dict]:
    """Regular-session 1h bars anchored to each session's open (09:30-10:30, ..., 15:30-16:00; on an early close
    the last hour is clipped, e.g. 12:30-13:00), built from 30m bars by the same rule as
    horizons.aggregate_session, which builds the hourly bars the backtests use: an hour is kept only when every
    30m bar inside it is present. Extended-hours bars are not used. Pure function."""
    buckets: dict[int, dict] = {}
    for b in sorted({bar["ts_ms"]: bar for bar in bars_30m}.values(), key=lambda bar: bar["ts_ms"]):
        bounds = _regular_bounds(_et(b["ts_ms"]).date())
        if bounds is None or not bounds[0] <= b["ts_ms"] < bounds[1]:
            continue
        start = bounds[0] + (b["ts_ms"] - bounds[0]) // HOUR_MS * HOUR_MS
        need = -(-(min(start + HOUR_MS, bounds[1]) - start) // HALF_HOUR_MS)
        buckets.setdefault(start, {"need": need, "bars": []})["bars"].append(b)
    out = []
    for start, item in sorted(buckets.items()):
        group = item["bars"]
        if len(group) < item["need"]:
            continue
        first = group[0]
        out.append(_bar(first["symbol"], "1h", start, first["open"], max(x["high"] for x in group),
                        min(x["low"] for x in group), group[-1]["close"], sum(x["volume"] for x in group),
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


WRITE_BATCH_SIZE = 2000


def store_fetch(db_path, symbol: str, interval: str, source: str, bars: list[dict],
                covered: tuple[int, int] | None, fetched_at: int) -> int:
    """Upsert bars in short bounded transactions and merge coverage on the final batch so live writers never stall."""
    rows = _rows(bars, fetched_at) if bars else []
    batches = [rows[i:i + WRITE_BATCH_SIZE] for i in range(0, len(rows), WRITE_BATCH_SIZE)] or [[]]
    with closing(_connect(db_path)) as connection:
        for index, batch in enumerate(batches):
            is_last = index == len(batches) - 1
            connection.execute("BEGIN IMMEDIATE")
            try:
                if batch:
                    connection.executemany(_UPSERT, batch)
                if is_last and covered and covered[1] > covered[0]:
                    _merge_coverage(connection, symbol, interval, source, covered[0], covered[1], fetched_at)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
    return len(bars)


def upsert_bars(db_path, bars: list[dict], fetched_at: int | None = None) -> int:
    """Idempotent upsert keyed by (symbol, interval, ts_ms, source) in bounded short transactions."""
    if not bars:
        return 0
    rows = _rows(bars, fetched_at or now_ms())
    with closing(_connect(db_path)) as connection:
        for i in range(0, len(rows), WRITE_BATCH_SIZE):
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.executemany(_UPSERT, rows[i:i + WRITE_BATCH_SIZE])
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


async def drain(timeout: float = 5.0) -> bool:
    """Cancel and wait for coalesced in-flight fetches on the current loop before executor/client shutdown."""
    loop = asyncio.get_running_loop()
    with _inflight_lock:
        tasks = [task for entry_loop, task in _inflight.values() if entry_loop is loop and not task.done()]
    if not tasks:
        return True
    for task in tasks:
        task.cancel()
    _, pending = await asyncio.wait(tasks, timeout=max(0.01, timeout))
    return not pending


async def _ensure_source(db_path, symbol, interval, source, start, end, now, refresh, clients) -> dict:
    """Fetch the missing parts of [start, end) from Schwab into the cache. Returns a status record."""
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
    client = clients.get("schwab") or schwab.get_client()
    state = client.state()
    if state not in ("ok", "expiring"):
        status = "unconfigured" if state == "unconfigured" else "unauthorized"
        text = {"unconfigured": "Schwab is not configured.", "needs_login": "Schwab login required.",
                "expired": "Schwab login expired; log in again (weekly)."}.get(state, "Schwab is unavailable.")
        return {**record, "status": status, "message": text}
    notes = []
    for lo, hi in gaps:
        try:
            record["requests"] += 1
            bars = await fetch_schwab(symbol, interval, lo, hi, client=client)
            covered = _schwab_covered(interval, lo, hi, bars, now)
            if covered is None:
                notes.append("Schwab returned no bars for part of the range; it will be asked again")
            elif covered[0] > lo:
                notes.append("Schwab history does not reach the start (depth); only the returned span is cached")
        except schwab.SchwabError as exc:
            record.update(status=_schwab_status(exc, client), message=str(exc), http_status=exc.status)
            break
        fetched_at = now_ms()
        await asyncio.to_thread(store_fetch, db_path, symbol, interval, source, bars, covered, fetched_at)
        record["bars_fetched"] += len(bars)
        if covered:
            record["fetched_ranges"].append([covered[0], covered[1]])
    if record["status"] == "cached" and record["requests"]:
        record["status"] = "ok"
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


async def get_history(symbol: str, interval: str, start, end, source: str = "schwab", *, db_path=None,
                      extended: bool = False, refresh: bool = False, now: int | None = None,
                      schwab_client=None) -> dict:
    """Cached, gap-filling Schwab history. Never blocks the event loop; degrades to a status instead of raising.

    source: 'schwab' ('auto' is accepted and means the same). Raises HistoryError only for invalid input.
    Returns:
        {"symbol", "interval", "start_ms", "end_ms", "extended", "requested_source", "used_source",
         "status": "ok"|"unavailable", "message", "sources": {"schwab": status record},
         "bars": [...], "bars_by_source": {"schwab": [...]}}"""
    symbol, start_ms, end_ms = _validate(symbol, interval, start, end, source)
    if interval == "1h":
        # 1h is never cached on its own: it is derived from cached 30m bars with session_hours, so it always matches
        # the hourly bars the backtests build (horizons.aggregate_session) and the stored 30m source. Legacy
        # clock-aligned 1h rows in an older cache are never read.
        base = await get_history(symbol, "30m", start_ms, end_ms, source, db_path=db_path, refresh=refresh, now=now,
                                 schwab_client=schwab_client)
        bars = await asyncio.to_thread(session_hours, base["bars"])
        message = base["message"]
        if extended:
            message = (message + " " if message else "") + "1h bars are regular-session only (anchored to the open)."
        return {**base, "interval": "1h", "extended": extended, "used_source": "schwab" if bars else None,
                "message": message,
                "bars": bars, "bars_by_source": {"schwab": bars}}
    db_path = Path(db_path) if db_path else default_db_path()
    now = now if now is not None else now_ms()
    clients = {"schwab": schwab_client}
    name = "schwab"
    key = (str(db_path), symbol, interval, name, start_ms, end_ms, refresh)
    record = await _coalesced(key, lambda: _ensure_source(db_path, symbol, interval, name, start_ms, end_ms,
                                                          now, refresh, clients))
    bars = await asyncio.to_thread(read_bars, db_path, symbol, interval, start_ms, end_ms, name, extended)
    overall = "unavailable" if not bars and record["status"] in DEGRADED else "ok"
    if bars and record["status"] in DEGRADED:
        overall = "partial"   # cached bars are served, but the gap fill failed
    message = f"schwab: {record['message']}" if record.get("message") else ""
    return {"symbol": symbol, "interval": interval, "start_ms": start_ms, "end_ms": end_ms, "extended": extended,
            "requested_source": source, "used_source": name if bars else None, "status": overall,
            "message": message, "sources": {name: record}, "bars": bars, "bars_by_source": {name: bars}}


# --------------------------------------------------------------------------- validation (one source)

def _fmt_ts(ts_ms: int, interval: str) -> str:
    local = _et(ts_ms)
    return local.strftime("%Y-%m-%d") if interval == "1d" else local.strftime("%Y-%m-%d %H:%M ET")


def bar_problems(bars: list[dict], interval: str, spike_pct: float | None = None) -> dict[int, list[str]]:
    """Internal-consistency checks for one source: non-finite values, impossible OHLC, bad volume, and isolated
    price spikes."""
    spike = (spike_pct if spike_pct is not None else SPIKE_PCT[interval]) / 100
    problems: dict[int, list[str]] = {}
    clean = []
    for b in bars:
        values = [b.get(key) for key in ("open", "high", "low", "close", "volume")]
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in values):
            problems[b["ts_ms"]] = ["nonfinite_value"]   # hard problem; skip the other checks for this bar
            continue
        clean.append(b)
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
    for prev, cur, nxt in zip(clean, clean[1:], clean[2:]):
        if prev["close"] <= 0:
            continue
        jump = cur["close"] / prev["close"] - 1
        back = nxt["close"] / prev["close"] - 1
        if abs(jump) > spike and abs(back) < spike / 2:
            problems.setdefault(cur["ts_ms"], []).append("isolated_spike")
    return problems


def expected_regular_starts(interval: str, start_ms: int, end_ms: int) -> list[int]:
    """Bar start times the exchange calendar expects in [start_ms, end_ms): one per session for 1d (keyed to
    midnight ET), otherwise every ``interval`` step from each session's open up to its (possibly early) close."""
    out = []
    day = _et(start_ms).date()
    last = _et(max(start_ms, end_ms - 1)).date()
    step = INTERVAL_MS[interval]
    while day <= last:
        bounds = _regular_bounds(day)
        if bounds is not None:
            if interval == "1d":
                key = _midnight_et_ms(day)
                if start_ms <= key < end_ms:
                    out.append(key)
            else:
                ts = bounds[0]
                while ts < bounds[1]:
                    if start_ms <= ts < end_ms:
                        out.append(ts)
                    ts += step
        day += timedelta(days=1)
    return out


def validate_bars(bars: list[dict], interval: str, start_ms: int | None = None, end_ms: int | None = None, *,
                  spike_pct: float | None = None) -> dict:
    """Intra-source validation of one series (pure function): duplicate timestamps, OHLC sanity, bars off the
    exchange calendar, and regular-session gaps against the calendar inside [start_ms, end_ms) (default: the
    span of the bars). Returns a structured report with a plain-language summary and a verdict:
    'insufficient_data', 'clean', 'minor_issues' (a few gaps or suspect bars) or 'problems'."""
    ordered = sorted(bars, key=lambda b: b["ts_ms"])
    counts_by_ts: dict[int, int] = {}
    for b in ordered:
        counts_by_ts[b["ts_ms"]] = counts_by_ts.get(b["ts_ms"], 0) + 1
    duplicates = sorted(ts for ts, n in counts_by_ts.items() if n > 1)
    unique = {}
    for b in ordered:
        unique.setdefault(b["ts_ms"], b)
    series = [unique[ts] for ts in sorted(unique)]
    regular = [b for b in series if b.get("session", "regular") == "regular"]
    if not series:
        report = {"interval": interval, "verdict": "insufficient_data",
                  "counts": {"bars": 0, "duplicates": 0, "suspect_bars": 0, "missing": 0, "off_calendar": 0,
                             "expected": 0}, "duplicates": [], "suspect_bars": [], "missing": {"times": [],
                  "ts_ms": [], "sessions": 0}, "off_calendar": [], "coverage_pct": None}
        report["summary"] = f"No {interval} bars to validate."
        return report
    lo = start_ms if start_ms is not None else series[0]["ts_ms"]
    hi = end_ms if end_ms is not None else series[-1]["ts_ms"] + (DAY_MS if interval == "1d" else INTERVAL_MS[interval])
    expected = expected_regular_starts(interval, lo, hi)
    expected_set = set(expected)
    present = {b["ts_ms"] for b in regular}
    missing = [ts for ts in expected if ts not in present]
    if interval == "1d":
        off_calendar = [b["ts_ms"] for b in series if lo <= b["ts_ms"] < hi and b["ts_ms"] not in expected_set]
    else:
        off_calendar = [b["ts_ms"] for b in regular if lo <= b["ts_ms"] < hi and b["ts_ms"] not in expected_set]
    missing_sessions = sorted({_et(ts).date() for ts in missing}) if interval != "1d" else []
    whole_sessions = [day for day in missing_sessions
                      if not any(_et(b["ts_ms"]).date() == day for b in regular)] if interval != "1d" else []
    problems = bar_problems(series, interval, spike_pct)
    suspects = [{"ts_ms": ts, "time": _fmt_ts(ts, interval), "reasons": reasons}
                for ts, reasons in sorted(problems.items())]
    hard = [s for s in suspects if set(s["reasons"]) - {"isolated_spike", "zero_volume_regular"}]
    coverage = (len(expected) - len(missing)) / len(expected) * 100 if expected else None
    if duplicates or hard or off_calendar or (coverage is not None and coverage < 95.0):
        verdict = "problems"
    elif missing or suspects:
        verdict = "minor_issues"
    else:
        verdict = "clean"
    report = {
        "interval": interval, "start_ms": lo, "end_ms": hi, "verdict": verdict,
        "counts": {"bars": len(series), "duplicates": len(duplicates), "suspect_bars": len(suspects),
                   "missing": len(missing), "off_calendar": len(off_calendar), "expected": len(expected)},
        "coverage_pct": round(coverage, 3) if coverage is not None else None,
        "duplicates": [{"ts_ms": ts, "time": _fmt_ts(ts, interval), "copies": counts_by_ts[ts]}
                       for ts in duplicates[:MAX_LIST]],
        "suspect_bars": suspects[:MAX_LIST],
        "missing": {"times": [_fmt_ts(t, interval) for t in missing[:MAX_LIST]], "ts_ms": missing[:MAX_LIST],
                    "sessions": len(missing_sessions), "whole_sessions": [d.isoformat() for d in whole_sessions[:MAX_LIST]]},
        "off_calendar": [_fmt_ts(t, interval) for t in off_calendar[:MAX_LIST]],
    }
    report["summary"] = _validation_summary(report)
    return report


def _n(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _validation_summary(report: dict) -> str:
    c, interval = report["counts"], report["interval"]
    parts = [f"{_n(c['bars'], interval + ' bar')}; the exchange calendar expects {c['expected']} regular-session "
             f"bar{'' if c['expected'] == 1 else 's'} in this window"
             + (f" ({report['coverage_pct']:g}% present)." if report["coverage_pct"] is not None else ".")]
    if c["missing"]:
        first = report["missing"]["times"][0]
        parts.append(f"{_n(c['missing'], 'expected bar')} missing (first {first}).")
    if c["duplicates"]:
        parts.append(f"{_n(c['duplicates'], 'timestamp')} appear more than once.")
    if c["off_calendar"]:
        parts.append(f"{_n(c['off_calendar'], 'bar')} fall outside the exchange calendar.")
    if c["suspect_bars"]:
        parts.append(f"{_n(c['suspect_bars'], 'suspect bar')} flagged (impossible OHLC, bad volume or isolated "
                     "spike).")
    verdict = {"clean": "clean", "minor_issues": "minor issues only",
               "problems": "problems; check the flagged bars before trusting a backtest"}
    parts.append(f"Verdict: {verdict[report['verdict']]}.")
    return " ".join(parts)


async def check_history(symbol: str, interval: str, start, end, *, db_path=None, fetch: bool = True,
                        spike_pct: float | None = None, now: int | None = None, schwab_client=None) -> dict:
    """Validate the cached (and, with fetch=True, gap-filled) regular-session Schwab bars for a window.
    Never raises for provider failures; invalid input raises HistoryError."""
    if fetch:
        history = await get_history(symbol, interval, start, end, "schwab", db_path=db_path, now=now,
                                    schwab_client=schwab_client)
        bars, start_ms, end_ms, status = history["bars"], history["start_ms"], history["end_ms"], history["status"]
        symbol = history["symbol"]
        source_status = {k: v for k, v in history["sources"]["schwab"].items() if k in ("status", "message")}
    else:
        symbol, start_ms, end_ms = _validate(symbol, interval, start, end, "schwab")
        path = Path(db_path) if db_path else default_db_path()
        stored = "30m" if interval == "1h" else interval
        bars = await asyncio.to_thread(read_bars, path, symbol, stored, start_ms, end_ms, "schwab", False)
        if interval == "1h":
            bars = await asyncio.to_thread(session_hours, bars)
        status, source_status = ("ok" if bars else "empty"), {"status": "cached", "message": ""}
    clock = now if now is not None else now_ms()
    if interval == "1h":   # a session hour is complete once its 30m bars are (clipped last hours may lag 30 minutes)
        cutoff = completion_cutoff("30m", clock) - HOUR_MS + 1
    else:
        cutoff = completion_cutoff(interval, clock)
    report = await asyncio.to_thread(validate_bars, bars, interval, start_ms, min(end_ms, cutoff),
                                     spike_pct=spike_pct)
    label = (f"{symbol} {interval} {_fmt_ts(start_ms, '1d')} to {_fmt_ts(end_ms - 1, '1d')} (Schwab, regular "
             "session): ")
    summary = label + report["summary"]
    if source_status["status"] in DEGRADED:
        summary += f" Note: Schwab is {source_status['status'].replace('_', ' ')}."
    return {"symbol": symbol, "status": status, "source": source_status, **report, "summary": summary}
