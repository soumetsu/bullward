"""Read a recorded receipt range in the order the backend saw it."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
import sqlite3

from .candles import load_observed_minutes
from .observations import SOURCE_LABELS
from .timeframes import aggregate_candles


def recorded_symbols(db_path: Path) -> list[dict]:
    if not db_path.exists():
        return []
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        return [
            {"symbol": ticker, "source": source, "label": SOURCE_LABELS[source],
             "first_receipt": first, "last_receipt": last}
            for ticker, source, first, last in connection.execute(
                """SELECT ticker, source, MIN(received_at_utc), MAX(received_at_utc)
                   FROM observations GROUP BY ticker, source ORDER BY MAX(received_at_utc) DESC, ticker"""
            )
            if source in SOURCE_LABELS
        ]


def replay_step(db_path: Path, ticker: str, start: datetime, end: datetime,
                interval: str, after_id: int | None, through_id: int | None, *,
                source: str | None = None, step: str = "receipt") -> dict:
    if start.utcoffset() is None or end.utcoffset() is None or start >= end:
        raise ValueError("Provide a timezone and an end time after the start.")
    if step not in ("receipt", "minute", "current") or (step == "current" and after_id is None):
        raise ValueError("Choose a replay step or provide the current receipt to restore.")
    if source is not None and source not in SOURCE_LABELS:
        raise ValueError("Unknown recording source.")
    start = start.astimezone(UTC)
    bounds = (start.isoformat(timespec="microseconds"), end.astimezone(UTC).isoformat(timespec="microseconds"))
    if not db_path.exists():
        return {"observation": None, "candles": [], "done": True, "through_id": 0}

    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        if source is None:
            sources = [row[0] for row in connection.execute(
                """SELECT DISTINCT source FROM observations
                   WHERE ticker = ? AND received_at_utc >= ? AND received_at_utc < ?""",
                (ticker, *bounds),
            ) if row[0] in SOURCE_LABELS]
            if len(sources) > 1:
                raise ValueError("Choose one recording source for this replay.")
            source = sources[0] if sources else None
        if through_id is None:
            through_id, = connection.execute(
                """SELECT COALESCE(MAX(id), 0) FROM observations
                   WHERE source = ? AND ticker = ? AND received_at_utc >= ? AND received_at_utc < ?""",
                (source, ticker, *bounds),
            ).fetchone()
        cursor = ("", 0)
        if after_id is not None:
            cursor = connection.execute(
                """SELECT received_at_utc, id FROM observations WHERE id = ? AND id <= ?
                   AND source = ? AND ticker = ? AND received_at_utc >= ? AND received_at_utc < ?""",
                (after_id, through_id, source, ticker, *bounds),
            ).fetchone()
            if cursor is None:
                raise ValueError("The replay cursor does not belong to this selection.")
        # Play visits the first receipt of each new minute, then the final
        # receipt. The candle query still includes every intervening update.
        query = """SELECT received_at_utc, id, source_time_ms, source_message_json ->> '$.price' FROM observations
                   WHERE source = ? AND ticker = ? AND received_at_utc >= ? AND received_at_utc < ?
                     AND id <= ? AND (received_at_utc, id)"""
        params = (source, ticker, *bounds, through_id)
        seek = cursor
        fast = step == "minute" and after_id is not None
        if fast:
            boundary = datetime.fromisoformat(cursor[0]).replace(second=0, microsecond=0) + timedelta(minutes=1)
            seek = (boundary.isoformat(timespec="microseconds"), 0)
        comparison = " >= " if step == "current" or fast else " > "
        frames = connection.execute(
            query + comparison + "(?, ?) ORDER BY received_at_utc, id LIMIT 2", (*params, *seek),
        ).fetchall()
        if fast and not frames:
            frames = connection.execute(
                query + " > (?, ?) ORDER BY received_at_utc DESC, id DESC LIMIT 1", (*params, *cursor),
            ).fetchall()

    if not frames:
        return {"observation": None, "candles": [], "done": True, "through_id": through_id}

    receipt, row_id, source_time_ms, price = frames[0]
    as_of = datetime.fromisoformat(receipt)
    minutes, _ = load_observed_minutes(
        db_path, ticker, as_of=as_of, received_from=start, through_id=through_id, at_id=row_id, source=source,
    )
    return {
        "observation": {"id": row_id, "received_at": receipt, "source_time_ms": source_time_ms, "price": price},
        "candles": aggregate_candles(minutes, interval, as_of),
        "done": len(frames) == 1,
        "through_id": through_id,
    }
