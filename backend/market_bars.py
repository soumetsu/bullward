"""Webull minute bars retain their actual acquisition time, separate from trade receipts."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from math import isfinite
import sqlite3
from typing import Literal

from .timeframes import trading_bounds
from .webull import WebullError

Session = Literal["RTH", "PRE", "ATH", "OVN", "ALL"]
SESSIONS = ("RTH", "PRE", "ATH", "OVN")
MINUTE = timedelta(minutes=1)


def normalize(row, fallback):
    try:
        when = datetime.fromisoformat(row["time"])
        if when.utcoffset() is None or when.second or when.microsecond:
            raise ValueError
        when = when.astimezone(UTC)
        session = row.get("trading_session") or row.get("trading_sessions") or fallback
        if session not in SESSIONS or (fallback and session != fallback):
            raise ValueError
        prices = tuple(float(row[k]) for k in ("open", "high", "low", "close"))
        op, hi, lo, close = prices
        volume = int(str(row["volume"])) if row.get("volume") is not None else None
        if (not all(isfinite(p) and p > 0 for p in prices)
                or not lo <= min(op, close) <= max(op, close) <= hi
                or (volume is not None and not 0 <= volume < 2**63)):
            raise ValueError
        return when, session, (*prices, volume)
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
        raise WebullError("invalid") from None


def store_bars(path, symbol, rows, origin, session=None, *, acquired=None):
    now = (acquired or datetime.now(UTC)).astimezone(UTC)
    values = []
    for raw in rows:
        minute, name, prices = normalize(raw, session)
        # Leave the forming minute to actual snapshot observations.
        if minute + MINUTE <= now:
            values.append((symbol, minute.strftime("%Y-%m-%dT%H:%M:%SZ"), name,
                           now.isoformat(timespec="microseconds"), origin, *prices))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS webull_bars (
            symbol TEXT NOT NULL, minute TEXT NOT NULL, session TEXT NOT NULL,
            acquired TEXT NOT NULL, origin TEXT NOT NULL,
            open REAL, high REAL, low REAL, close REAL, volume INTEGER,
            PRIMARY KEY(symbol, minute, acquired))""")
        for value in values:
            prior = db.execute("""SELECT open,high,low,close,volume FROM webull_bars
                                  WHERE symbol=? AND minute=? ORDER BY acquired DESC LIMIT 1""",
                               value[:2]).fetchone()
            if prior != value[5:]:
                db.execute("INSERT INTO webull_bars VALUES (?,?,?,?,?,?,?,?,?,?)", value)
        return db.total_changes


def merge_minutes(db, symbol, observations, session, through, known_at):
    """Prefer complete provider OHLCV. For decisions, constrain both clocks independently."""
    combined = {r["candle"]["timestamp"]: r for r in observations} if session in ("RTH", "ALL") else {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='webull_bars'").fetchone():
        rows = db.execute("""SELECT minute, session, open, high, low, close, volume
            FROM webull_bars WHERE symbol=? AND (?='ALL' OR session=?)
            AND minute < ? AND acquired <= ? ORDER BY minute, acquired""",
            (symbol, session, session, through.strftime("%Y-%m-%dT%H:%M:00Z"),
             known_at.isoformat(timespec="microseconds")))
        for timestamp, name, op, high, low, close, volume in rows:
            combined[timestamp] = {"session": name, "ended": True, "candle": {
                "timestamp": timestamp, "open": op, "high": high, "low": low,
                "close": close, "volume": volume}}
    return [combined[key] for key in sorted(combined)]


def candle_session(start, selection):
    for name in SESSIONS if selection == "ALL" else (selection,):
        bounds = trading_bounds(start, name)
        if bounds and bounds[0] <= start < bounds[1]:
            return name
    raise ValueError("Choose a candle in the selected trading session.")
