"""Server-side entry engine for live paper automation runs.

The browser no longer relays candles. A backend task (main.py lifespan) aggregates completed one-minute
bars from the local candle store (snapshot observations and stored Webull minute bars) using
``timeframes.aggregate_candles`` into the run's configured interval (1m, 5m, 15m, 1h), claims each newly
completed ET regular-session bucket via ``claim_candle``, and runs OpenAI reviews asynchronously.

The unique job per (book, strategy, symbol, interval, candle) keeps claims idempotent, so a duplicate
POST from an old page or a backend restart is harmless. Deterministic strategies finish inside
``claim_candle`` with no image and no model call. OpenAI runs go through ``analyze_candle_async``:
structured frozen facts by default, or an optional server-rendered PNG when ``chart_image`` is opted in
and ``chart_render.rendered_evidence`` matches the facts.

Replay runs stay browser-stepped: their clock is the replay cursor, not wall time.
"""

import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
from itertools import groupby
import json
import logging
import math
import sqlite3

from . import paper_automation as pa
from .decisions import SnapshotRequest, request_decision
from .observations import SOURCE
from .paper import MAX_DECISION_AGE, has_automation, stamp
from .timeframes import INTERVAL_MINUTES, aggregate_candles, trading_bounds
from . import venues

logger = logging.getLogger(__name__)
PASS_SECONDS = 2.0
MAX_ATTEMPTS = 3
ANALYSIS_CONCURRENCY = 4
SUPPORTED_INTERVALS = ("1m", "5m", "15m", "1h")
_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_MINUTE = timedelta(minutes=1)


def _reader(db_path):
    connection = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return closing(connection)


def active_runs(db_path):
    """Enabled live runs with their symbols, read in one short read-only transaction."""
    with _reader(db_path) as reader:
        if not has_automation(reader):
            return []
        runs = [dict(row) for row in reader.execute(
            "SELECT * FROM paper_automation_runs WHERE enabled = 1 AND replay_start IS NULL ORDER BY rowid")]
        members = venues.exists(reader, "run_symbols")
        for run in runs:
            tickers = [r[0] for r in reader.execute(
                "SELECT ticker FROM run_symbols WHERE run = ? ORDER BY rowid", (run["id"],))] if members else []
            run["symbols"] = tickers or [run["symbol"]]
    return runs


def _bucket(minute, interval):
    """(start, end) of the regular-session candle containing ``minute``, or None outside the session."""
    if interval not in INTERVAL_MINUTES:
        return None
    session = trading_bounds(minute, "RTH")
    if session is None or not session[0] <= minute < session[1]:
        return None
    opened, closed = session
    if interval == "1d":
        return opened, closed
    duration = timedelta(minutes=INTERVAL_MINUTES[interval])
    start = opened + ((minute - opened) // duration) * duration
    return start, min(start + duration, closed)


def _completed_minutes(reader, symbol, lower, now):
    """Bounded index read of completed regular-session 1m bars in [lower, now). Never scans full history."""
    now_utc = now.astimezone(UTC)
    lower_utc = lower.astimezone(UTC).replace(second=0, microsecond=0)
    cutoff_iso = stamp(now_utc)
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
    if venues.exists(reader, "webull_bars"):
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


def due_candles(reader, run, symbol, now):
    """Completed aligned bucket starts in ET regular session that ended by ``now``, end after the run
    started, are still within MAX_DECISION_AGE, and have no job yet. Bounded index range reads only."""
    interval = run["interval"]
    if interval not in INTERVAL_MINUTES:
        return []
    now_utc = now.astimezone(UTC)
    lower = (now_utc - MAX_DECISION_AGE - timedelta(minutes=INTERVAL_MINUTES[interval])).replace(
        second=0, microsecond=0,
    )
    minutes = _completed_minutes(reader, symbol, lower, now_utc)
    if not minutes:
        return []
    handled = {row[0] for row in reader.execute(
        """SELECT candle FROM paper_automation_jobs WHERE book = ? AND strategy = ? AND symbol = ?
           AND interval = ? AND candle >= ?""",
        (run["book"], run["strategy"], symbol, interval, lower.strftime(_FORMAT)))}
    started = datetime.fromisoformat(run["started_at"]).astimezone(UTC)
    due = []
    for item in aggregate_candles(minutes, interval, now_utc):
        if not item["ended"]:
            continue
        candle = item["candle"]["timestamp"]
        if candle in handled:
            continue
        start = datetime.fromisoformat(candle).astimezone(UTC)
        bounds = _bucket(start, interval)
        if not bounds or bounds[0] != start:
            continue
        _, end = bounds
        if end <= now_utc and end > started and now_utc - end <= MAX_DECISION_AGE:
            due.append(start)
    return due


def awaiting_analysis(reader, run, symbol, now):
    """Jobs claimed for this run symbol that still need the OpenAI review (fresh candles only)."""
    interval = run["interval"]
    if interval not in INTERVAL_MINUTES:
        return []
    now_utc = now.astimezone(UTC)
    lower = (now_utc - MAX_DECISION_AGE - timedelta(minutes=INTERVAL_MINUTES[interval])).strftime(_FORMAT)
    rows = reader.execute(
        """SELECT id, run_id, cutoff FROM paper_automation_jobs WHERE book = ? AND strategy = ? AND symbol = ?
           AND interval = ? AND candle >= ? AND status = 'awaiting_capture' AND run_id = ?""",
        (run["book"], run["strategy"], symbol, interval, lower, run["id"]))
    return [dict(row) for row in rows if now_utc - datetime.fromisoformat(row["cutoff"]).astimezone(UTC) <= MAX_DECISION_AGE]


class EntryEngine:
    """One instance per backend process. ``claim_pass`` is synchronous (run it in a worker thread)."""

    def __init__(self, db_path, source="Webull", decide=request_decision):
        self.db_path = db_path
        self.source = source
        self.decide = decide
        self.attempts = {}
        self.analyzing = set()

    def claim_pass(self, now=None):
        """Claim every due candle of every enabled live run. Returns (events, jobs awaiting AI analysis)."""
        now = now or datetime.now(UTC)
        events, awaiting = [], []
        runs = active_runs(self.db_path)
        live = {run["id"] for run in runs}
        self.attempts = {key: count for key, count in self.attempts.items() if key[0] in live}
        for run in runs:
            for symbol in run["symbols"]:
                with _reader(self.db_path) as reader:
                    due = due_candles(reader, run, symbol, now)
                stopped = False
                for start in due:
                    key = (run["id"], symbol, start)
                    if self.attempts.get(key, 0) >= MAX_ATTEMPTS:
                        continue
                    request = SnapshotRequest(symbol=symbol, interval=run["interval"], timestamp=start,
                                              short=run["short_window"], long=run["long_window"], book=run["book"])
                    try:
                        result = pa.claim_candle(self.db_path, run["id"], request, self.source)
                    except Exception as error:
                        self.attempts[key] = self.attempts.get(key, 0) + 1
                        logger.warning("Entry claim failed for %s %s %s: %s", run["id"], symbol, start, error)
                        events.append((run["id"], symbol, start.strftime(_FORMAT), "error"))
                        continue
                    status = result.get("status")
                    if status == "outside_run":
                        # Not claimable yet (clock skew) or before the run; try again next pass, bounded.
                        self.attempts[key] = self.attempts.get(key, 0) + 1
                    events.append((run["id"], symbol, start.strftime(_FORMAT), status))
                    if status == "stopped":
                        stopped = True
                        break
                if stopped:
                    break
                with _reader(self.db_path) as reader:
                    awaiting.extend(job for job in awaiting_analysis(reader, run, symbol, now)
                                    if job["id"] not in self.analyzing)
        return events, awaiting

    def analyze(self, run_id, job_id):
        """OpenAI review (sync entry point). Model calls happen outside any database transaction."""
        try:
            return pa.analyze_candle(self.db_path, run_id, job_id, pa.AutomationAnalysis(), self.decide)
        except ValueError as error:
            logger.warning("Entry analysis for job %s ended: %s", job_id, error)
            return None

    async def analyze_async(self, run_id, job_id):
        """Async OpenAI review: server chart rendering and news relevance run on pooled async helpers."""
        try:
            return await pa.analyze_candle_async(self.db_path, run_id, job_id, pa.AutomationAnalysis(), self.decide)
        except ValueError as error:
            logger.warning("Entry analysis for job %s ended: %s", job_id, error)
            return None

    async def run(self, interval=PASS_SECONDS, on_events=None):
        """Backend task. Claims never wait for model calls; analyses run as bounded background tasks.
        ``on_events`` (optional) receives each pass's claim events, e.g. for the live verification tool."""
        limit = asyncio.Semaphore(ANALYSIS_CONCURRENCY)
        tasks = set()

        async def review(job):
            try:
                async with limit:
                    await self.analyze_async(job["run_id"], job["id"])
            finally:
                self.analyzing.discard(job["id"])

        try:
            while True:
                try:
                    events, awaiting = await asyncio.to_thread(self.claim_pass)
                    if on_events is not None:
                        on_events(events)
                    for job in awaiting:
                        if job["id"] in self.analyzing:
                            continue
                        self.analyzing.add(job["id"])
                        task = asyncio.create_task(review(job))
                        tasks.add(task)
                        task.add_done_callback(tasks.discard)
                except Exception:
                    logger.exception("Automation entry engine pass failed")
                await asyncio.sleep(interval)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def automation_symbols(db_path):
    """Symbols of enabled live runs, so the backend feeds them without a browser chart open."""
    try:
        return {symbol for run in active_runs(db_path) for symbol in run["symbols"]}
    except sqlite3.Error:
        return set()
