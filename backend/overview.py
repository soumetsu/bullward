"""Read-only workstation marks, exchange schedule and local data coverage."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
import sqlite3

from .observations import SOURCE
from .paper import _price
from .timeframes import EASTERN, trading_bounds


def market_session(now):
    for code in ("RTH", "PRE", "ATH", "OVN"):
        bounds = trading_bounds(now, code)
        if bounds and bounds[0] <= now < bounds[1]:
            return code
    return "closed" if now.astimezone(EASTERN).year == 2026 else "unknown"


def has_bars(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='webull_bars'").fetchone()


def latest_mark(db, symbol, before, *, regular=False):
    """Compare the latest snapshot and completed bar using their market times."""
    best = None
    if has_bars(db):
        row = db.execute(
            """SELECT minute, close, session FROM webull_bars
               WHERE symbol=? AND minute < ? AND (?=0 OR session='RTH')
               ORDER BY minute DESC, acquired DESC LIMIT 1""",
            (symbol, before.strftime("%Y-%m-%dT%H:%M:00Z"), regular),
        ).fetchone()
        if row:
            best = (_price(row[1]), datetime.fromisoformat(row[0]) + timedelta(minutes=1), row[2], "minute close")
    if db.execute("SELECT 1 FROM observations WHERE source=? AND ticker=? LIMIT 1", (SOURCE, symbol)).fetchone():
        for ms, raw in db.execute(
            """SELECT o.source_time_ms, o.source_message_json ->> '$.price'
               FROM observations o WHERE o.ticker=? AND o.source=? AND o.source_time_ms < ?
                 AND NOT EXISTS (SELECT 1 FROM observations r WHERE r.source=o.source AND r.ticker=o.ticker
                     AND r.source_event_id=o.source_event_id AND r.revision_of_id=o.id)
               ORDER BY o.source_time_ms DESC, o.id DESC""", (symbol, SOURCE, int(before.timestamp()*1000)),
        ):
            when = datetime.fromtimestamp(ms / 1000, UTC)
            if best and when <= best[1]:
                break
            session = market_session(when)
            if (not regular or session == "RTH") and (price := _price(raw)) is not None:
                return price, when, session, "last trade"
    return best or (None, None, None, None)


def coverage(path):
    with closing(sqlite3.connect(path)) as db:
        recordings = {source: dict(count=count, first=first, last=last)
                      for source, count, first, last in db.execute(
                          """SELECT source, COUNT(*), MIN(received_at_utc), MAX(received_at_utc)
                             FROM observations GROUP BY source""")}
        counts = {}
        if has_bars(db):
            counts = dict(db.execute("""SELECT session, COUNT(DISTINCT minute) FROM webull_bars
                                        WHERE symbol='AAPL' GROUP BY session"""))
    return {"recordings": recordings, "saved_minutes": counts}
