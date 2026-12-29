"""Bounded reads of stored prints and bars that PAPER and LIVE share: the minutes behind an entry candle, the candles
that are due, and the one-minute bars and fresh trade behind an exit.

Read only, on the caller's connection (sqlite3.Row rows). No paper, news, model or broker import and no clock."""
from datetime import UTC, datetime, timedelta
from itertools import groupby
import json
import math

from .observations import SOURCE
from .signal_core import candle_bounds
from .timeframes import EASTERN, INTERVAL_MINUTES, aggregate_candles, session_bounds, trading_bounds

_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_MINUTE = timedelta(minutes=1)
EXIT_QUOTE_MAX_AGE_MS = 60_000   # older prints and option quotes never move stops, targets, trails or the high-water mark


def _stamp(moment):
    return moment.isoformat(timespec="microseconds")


def sessions(since, now, limit=120):
    """Regular sessions (open, close) of the ET days from ``since`` to ``now`` (bounded day walk)."""
    day, end, out = since.astimezone(EASTERN).date(), now.astimezone(EASTERN).date(), []
    for _ in range(limit):
        if day > end:
            break
        bounds = session_bounds(day)
        if bounds:
            out.append(bounds)
        day += timedelta(days=1)
    return out


def observation(reader, row_id, symbol):
    return reader.execute(
        """SELECT id, source_time_ms, received_at_utc, source_message_json ->> '$.price' AS price
           FROM observations WHERE id = ? AND ticker = ?""",
        (row_id, symbol),
    ).fetchone()


def last_trade(reader, symbol):
    if not reader.execute("SELECT 1 FROM observations WHERE source=? AND ticker=? LIMIT 1",
                          (SOURCE, symbol)).fetchone():
        return None
    row = reader.execute(
        """SELECT id FROM observations WHERE ticker=? AND source=?
           ORDER BY source_time_ms DESC, id DESC LIMIT 1""", (symbol, SOURCE)
    ).fetchone()
    return observation(reader, row[0], symbol) if row else None


def completed_minutes(reader, symbol, lower, now, known_at=None):
    """Bounded index read of completed regular-session 1m bars in [lower, now). Never scans full history. Data received
    after ``known_at`` (default ``now``) is left out; a later ``known_at`` reads a past window with what arrived since."""
    now_utc = now.astimezone(UTC)
    lower_utc = lower.astimezone(UTC).replace(second=0, microsecond=0)
    cutoff_iso = _stamp((known_at or now).astimezone(UTC))
    # Only minutes whose 1m bar has fully closed by ``now`` (minute + 1m <= now).
    latest_closed = now_utc.replace(second=0, microsecond=0)
    if latest_closed <= lower_utc:
        return []
    combined = {}
    rows = reader.execute(
        """WITH windowed AS (
               SELECT id, source_time_ms, received_at_utc, source_message_json, revision_of_id
               FROM observations
               WHERE ticker = ? AND source_time_ms >= ? AND source_time_ms < ?
                 AND source = ? AND received_at_utc <= ?
           )
           SELECT source_time_ms, source_message_json FROM windowed
           WHERE id NOT IN (SELECT revision_of_id FROM windowed WHERE revision_of_id IS NOT NULL)
           ORDER BY source_time_ms, received_at_utc, id""",
        (symbol, int(lower_utc.timestamp() * 1000), int(latest_closed.timestamp() * 1000), SOURCE, cutoff_iso),
    )
    for minute_index, group in groupby(rows, key=lambda row: row[0] // 60_000):
        prices = []
        for _, payload in group:
            try:
                price = float(json.loads(payload)["price"])
            except (KeyError, TypeError, ValueError):
                continue
            if math.isfinite(price) and price > 0:
                prices.append(price)
        if not prices:
            continue
        start = datetime.fromtimestamp(minute_index * 60, UTC)
        if start + _MINUTE > now_utc:
            continue
        ts = start.strftime(_FORMAT)
        combined[ts] = {
            "session": "RTH", "ended": True,
            "candle": {"timestamp": ts, "open": prices[0], "high": max(prices),
                       "low": min(prices), "close": prices[-1], "volume": None},
        }
    if reader.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='webull_bars'").fetchone():
        for row in reader.execute(
            """SELECT minute, open, high, low, close, volume FROM webull_bars
               WHERE symbol = ? AND session = 'RTH' AND minute >= ? AND minute < ? AND acquired <= ?
               ORDER BY minute, acquired""",
            (symbol, lower_utc.strftime(_FORMAT), latest_closed.strftime(_FORMAT), cutoff_iso),
        ):
            start = datetime.fromisoformat(row[0]).astimezone(UTC)
            if start + _MINUTE > now_utc:
                continue
            ts = start.strftime(_FORMAT)
            combined[ts] = {
                "session": "RTH", "ended": True,
                "candle": {"timestamp": ts, "open": row[1], "high": row[2],
                           "low": row[3], "close": row[4], "volume": row[5]},
            }
    return [combined[key] for key in sorted(combined)]


def due_buckets(reader, symbol, interval, now, *, since, max_age):
    """Starts of the completed ``interval`` candles that ended after ``since`` and at most ``max_age`` before ``now``,
    oldest first: regular session, aligned to the open, built only from bounded index range reads. The caller leaves out
    the candles it has handled. Daily candles are not covered (they are decided at the next open)."""
    if interval not in INTERVAL_MINUTES or interval == "1d":
        return []
    now = now.astimezone(UTC)
    lower = (now - max_age - timedelta(minutes=INTERVAL_MINUTES[interval])).replace(second=0, microsecond=0)
    due = []
    for item in aggregate_candles(completed_minutes(reader, symbol, lower, now), interval, now):
        start = datetime.fromisoformat(item["candle"]["timestamp"]).astimezone(UTC)
        bounds = candle_bounds(start, interval)
        if item["ended"] and bounds and bounds[0] == start and since < bounds[1] <= now and now - bounds[1] <= max_age:
            due.append(start)
    return due


def completed_bars(reader, symbol, lower, now):
    """Regular-session bars of ``window_bars`` starting in [lower, now). Pre-market and after-hours prints never
    trigger a stop or count as held time, and are not even read, so an overnight hold costs one empty check."""
    now = now.astimezone(UTC)
    return [bar for opened, closed in sessions(lower, now) if opened < now and closed > lower
            for bar in window_bars(reader, symbol, max(lower.astimezone(UTC), opened), closed, now)]


def window_bars(reader, symbol, lower, upper, now):
    """Completed one-minute trade bars starting in [lower, upper) built from prints received by ``now``, oldest first,
    each as (candle, late). Prints that reached us more than EXIT_QUOTE_MAX_AGE_MS after their market time are left
    out; ``late`` is True when a bar holds nothing else. The first bar starts at ``lower`` itself, so a bar opened
    mid-minute holds only the prints since the entry. Bounded: one indexed range read on
    observations(ticker, source_time_ms) from the position's last processed bar, never the symbol's whole history.
    Same rows and revision rule as paper._live_candles (candles.load_observed_minutes)."""
    latest_closed = min(upper, now.replace(second=0, microsecond=0))
    if latest_closed <= lower:
        return []
    cutoff = _stamp(now)
    rows = reader.execute(
        """SELECT o.source_time_ms, o.received_at_utc, o.source_message_json ->> '$.price' FROM observations AS o
           WHERE o.ticker = ? AND o.source_time_ms >= ? AND o.source_time_ms < ? AND o.source = ?
             AND o.received_at_utc <= ?
             AND NOT EXISTS (
                 SELECT 1 FROM observations AS r
                 WHERE o.source_event_id IS NOT NULL AND r.source = o.source AND r.ticker = o.ticker
                   AND r.source_event_id = o.source_event_id AND r.revision_of_id = o.id AND r.received_at_utc <= ?)
           ORDER BY o.source_time_ms, o.received_at_utc, o.id""",
        (symbol, math.ceil(lower.timestamp() * 1000), int(latest_closed.timestamp() * 1000), SOURCE,
         cutoff, cutoff))
    bars = []
    for minute, group in groupby(rows, key=lambda r: r[0] // 60_000):
        prices, delayed = [], []
        for source_ms, received, price in group:
            try:
                value = float(price)
            except (TypeError, ValueError):
                continue
            late = datetime.fromisoformat(received).timestamp() * 1000 - source_ms > EXIT_QUOTE_MAX_AGE_MS
            (delayed if late else prices).append(value)
        late = not prices
        prices = prices or delayed
        if prices:
            start = datetime.fromtimestamp(minute * 60, UTC)
            bars.append(({"timestamp": start.strftime(_FORMAT), "open": prices[0], "high": max(prices),
                          "low": min(prices), "close": prices[-1], "volume": None}, late))
    return bars


def fresh_trade(reader, symbol, now, opened):
    """The latest trade print when it may drive price-based exits (stamped after the entry, inside the regular session
    and at most EXIT_QUOTE_MAX_AGE_MS old at ``now``), else None. Stale or late-delivered prints never trigger a stop,
    target, trail or scale-out; only time, session, 0DTE and event flattens act without a fresh print."""
    trade = last_trade(reader, symbol)
    if not trade or trade["price"] is None or trade["source_time_ms"] < int(opened.timestamp() * 1000):
        return None
    printed = datetime.fromtimestamp(trade["source_time_ms"] / 1000, UTC)
    bounds = trading_bounds(printed, "RTH")
    if not bounds or not bounds[0] <= printed < bounds[1]:
        return None
    return trade if abs(now.timestamp() * 1000 - trade["source_time_ms"]) <= EXIT_QUOTE_MAX_AGE_MS else None


def new_bars(reader, symbol, now, opened, last_bar):
    """(fresh trade or None, new completed bars after ``last_bar`` as (candle, late)). Bars delivered on time are
    always evaluated, including bars that closed while the engine was down or the position was exiting (catch-up);
    a bar holding a late-delivered print (``late``) must never drive a price exit. Bounded per pass: the read starts
    at the position's last processed bar. The entry minute counts from the fill on: earlier prints are not its own."""
    first = opened.replace(second=0, microsecond=0)
    latest_closed = now.replace(second=0, microsecond=0) - timedelta(minutes=1)
    trade = fresh_trade(reader, symbol, now, opened)
    if latest_closed < first or (last_bar and latest_closed.strftime(_FORMAT) <= last_bar):
        return trade, []
    lower = max(opened, datetime.strptime(last_bar, _FORMAT).replace(tzinfo=UTC) + timedelta(minutes=1)) \
        if last_bar else opened
    return trade, completed_bars(reader, symbol, lower, now)
