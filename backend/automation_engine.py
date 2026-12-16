"""Server-side entry engine for live paper automation runs.

The browser no longer relays candles. A backend task (main.py lifespan) finds each newly completed candle of every
enabled live run symbol in the local candle store (snapshot observations and stored Webull minute bars) and calls
the existing ``claim_candle`` path. The unique job per (book, strategy, symbol, interval, candle) keeps it
idempotent, so a duplicate POST from an old page is harmless. Deterministic strategies finish inside
``claim_candle`` with no image and no model call. OpenAI runs then go through ``analyze_candle`` with structured
frozen facts only: there is no server-side chart renderer, so no PNG is sent (see docs gap in the run report).

Replay runs stay browser-stepped: their clock is the replay cursor, not wall time.
"""

import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
import logging
import sqlite3

from . import paper_automation as pa
from .decisions import SnapshotRequest, request_decision
from .observations import SOURCE
from .paper import MAX_DECISION_AGE, has_automation
from .timeframes import INTERVAL_MINUTES, trading_bounds
from . import venues

logger = logging.getLogger(__name__)
PASS_SECONDS = 2.0
MAX_ATTEMPTS = 3
ANALYSIS_CONCURRENCY = 4
_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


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
    session = trading_bounds(minute, "RTH")
    if session is None or not session[0] <= minute < session[1]:
        return None
    opened, closed = session
    if interval == "1d":
        return opened, closed
    duration = timedelta(minutes=INTERVAL_MINUTES[interval])
    start = opened + ((minute - opened) // duration) * duration
    return start, min(start + duration, closed)


def due_candles(reader, run, symbol, now):
    """Candle starts that completed by ``now``, end after the run started, are still fresh enough to trade
    (MAX_DECISION_AGE) and have no job yet. Bounded index range reads only, never a full-history scan."""
    interval = run["interval"]
    lower = now - MAX_DECISION_AGE - timedelta(minutes=INTERVAL_MINUTES[interval])
    minutes = {datetime.fromtimestamp(row[0] * 60, UTC) for row in reader.execute(
        """SELECT DISTINCT source_time_ms / 60000 FROM observations
           WHERE ticker = ? AND source_time_ms >= ? AND source_time_ms < ? AND source = ?""",
        (symbol, int(lower.timestamp() * 1000), int(now.timestamp() * 1000), SOURCE))}
    if venues.exists(reader, "webull_bars"):
        minutes.update(datetime.fromisoformat(row[0]) for row in reader.execute(
            """SELECT DISTINCT minute FROM webull_bars WHERE symbol = ? AND session = 'RTH'
               AND minute >= ? AND minute < ?""", (symbol, lower.strftime(_FORMAT), now.strftime(_FORMAT))))
    handled = {row[0] for row in reader.execute(
        """SELECT candle FROM paper_automation_jobs WHERE book = ? AND strategy = ? AND symbol = ?
           AND interval = ? AND candle >= ?""",
        (run["book"], run["strategy"], symbol, interval, lower.strftime(_FORMAT)))}
    started = datetime.fromisoformat(run["started_at"])
    due = set()
    for minute in minutes:
        bounds = _bucket(minute, interval)
        if not bounds:
            continue
        start, end = bounds
        if end <= now and end > started and now - end <= MAX_DECISION_AGE and start.strftime(_FORMAT) not in handled:
            due.add(start)
    return sorted(due)


def awaiting_analysis(reader, run, symbol, now):
    """Jobs claimed for this run symbol that still need the OpenAI review (fresh candles only)."""
    lower = (now - MAX_DECISION_AGE - timedelta(minutes=INTERVAL_MINUTES[run["interval"]])).strftime(_FORMAT)
    return [dict(row) for row in reader.execute(
        """SELECT id, run_id, cutoff FROM paper_automation_jobs WHERE book = ? AND strategy = ? AND symbol = ?
           AND interval = ? AND candle >= ? AND status = 'awaiting_capture' AND run_id = ?""",
        (run["book"], run["strategy"], symbol, run["interval"], lower, run["id"]))]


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
        """OpenAI review with structured frozen facts. Model calls happen outside any database transaction."""
        try:
            return pa.analyze_candle(self.db_path, run_id, job_id, pa.AutomationAnalysis(), self.decide)
        except ValueError as error:
            logger.warning("Entry analysis for job %s ended: %s", job_id, error)
            return None

    async def run(self, interval=PASS_SECONDS):
        """Backend task. Claims never wait for model calls; analyses run as bounded background tasks."""
        limit = asyncio.Semaphore(ANALYSIS_CONCURRENCY)
        tasks = set()

        async def review(job):
            try:
                async with limit:
                    await asyncio.to_thread(self.analyze, job["run_id"], job["id"])
            finally:
                self.analyzing.discard(job["id"])

        try:
            while True:
                try:
                    _, awaiting = await asyncio.to_thread(self.claim_pass)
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
