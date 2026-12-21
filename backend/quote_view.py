"""Read-only chart sidebar data. Keep regular snapshots separate from later trades."""

from contextlib import closing
from datetime import UTC, datetime, time, timedelta
import re
import sqlite3

from . import stocks
from .overview import market_session
from .timeframes import EASTERN, session_bounds


def _history(db, symbol, quote):
    """One session of minute closes and two exact prior-session lookups, all indexed."""
    when = datetime.fromtimestamp(quote["time"] / 1000, EASTERN)
    bounds = session_bounds(when.date())
    if not bounds:
        return {}
    start, end = (t.strftime("%Y-%m-%dT%H:%M:%SZ") for t in bounds)
    closes = dict(db.execute(
        """SELECT minute, close FROM webull_bars WHERE symbol=? AND minute>=? AND minute<?
           AND session='RTH' ORDER BY minute, acquired""", (symbol, start, end)))
    values = [v for v in closes.values() if stocks._finite(v) and v > 0]
    result = {"points": values[::max(1, (len(values) + 39) // 40)]}
    for label, days in (("1W", 7), ("1M", 30)):
        day = when.date() - timedelta(days=days)
        for _ in range(7):
            prior = session_bounds(day)
            if prior:
                break
            day -= timedelta(days=1)
        if not prior:
            continue
        last = (prior[1] - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        row = db.execute("SELECT close FROM webull_bars WHERE symbol=? AND minute=? AND session='RTH' "
                         "ORDER BY acquired DESC LIMIT 1", (symbol, last)).fetchone()
        if not row:
            key = int(datetime.combine(day, time.min, EASTERN).timestamp() * 1000)
            row = db.execute("SELECT close FROM history_bars WHERE symbol=? AND interval='1d' "
                             "AND ts_ms=? AND source='schwab'", (symbol, key)).fetchone()
        if row and stocks._finite(row[0]) and row[0] > 0:
            result[label] = row[0]
    return result


def is_contract(symbol):
    return bool(re.fullmatch(r"[A-Z.]{1,6}\d{6}[CP]\d{8}", symbol))


def viewer(symbols, db_path):
    equities = [s for s in symbols if not is_contract(s)]
    directory = stocks.listings()
    latest = stocks._schwab_tape(symbols)
    regular = stocks._webull_tape(equities) if equities else {}
    now = datetime.now(UTC)
    items = []
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for symbol in symbols:
            trade = latest.get(symbol)
            row = regular.get(symbol)
            item = dict(symbol=symbol, name=directory.get(symbol))
            if row:
                item.update(row)
                item.update(_history(db, symbol, row))
                if trade:
                    item["extended"] = stocks.extended_trade(
                        dict(price=row["last"], **row), trade["last"], trade.get("trade_time_ms"), now, trade["delayed"])
            elif trade:
                # Options use their own quote. Never call an extended stock trade the regular close.
                stamp = trade.get("trade_time_ms")
                if symbol not in equities or (stamp and market_session(datetime.fromtimestamp(stamp / 1000, UTC)) == "RTH"):
                    item.update(trade)
            items.append(item)
    return {"items": items, "viewer": True}
