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

Auto-selected runs (Prompt 78 E): the same loop schedules Tier-2 strategy selection tasks
(``strategy_selection.SelectionSupervisor``) at run start, about every 30 minutes and on an owner re-check. Those
tasks call the AI router out of band and write the active set; ``claim_candle`` only reads the latest active set
(in memory) and never awaits a model.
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
RECOVERY_RETRY_SECONDS, RECOVERY_RETRY_MAX_SECONDS = 2.0, 60.0
ANALYSIS_CONCURRENCY = 4
DAILY_WAIT, DAILY_LATEST = timedelta(minutes=1), timedelta(minutes=3)
HEARTBEAT_INTERVAL = timedelta(seconds=30)
SUPPORTED_INTERVALS = ("1m", "5m", "15m", "1h", "1d")
_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_MINUTE = timedelta(minutes=1)


def _reader(db_path):
    connection = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return closing(connection)


def active_runs(db_path, include_paused=False):
    """Enabled live runs with their symbols, read in one short read-only transaction. Paused runs (Prompt 79 E2) are
    left out unless ``include_paused``: they claim no candles and get no selection re-checks."""
    with _reader(db_path) as reader:
        if not has_automation(reader):
            return []
        pausable = "paused_at" in {row[1] for row in reader.execute("PRAGMA table_info(paper_automation_runs)")}
        unpaused = "" if include_paused or not pausable else " AND paused_at IS NULL"
        runs = [dict(row) for row in reader.execute(
            "SELECT * FROM paper_automation_runs WHERE enabled = 1 AND replay_start IS NULL" + unpaused
            + " ORDER BY rowid")]
        members = venues.exists(reader, "run_symbols")
        settings = venues.exists(reader, "automation_run_settings")
        columns = {row[1] for row in reader.execute("PRAGMA table_info(automation_run_settings)")} if settings else set()
        has_standing = venues.exists(reader, "standing_versions")
        has_positions = venues.exists(reader, "automation_positions")
        from . import universe
        for run in runs:
            run["selection"], run["horizon"] = None, None
            if "selection" in columns:
                found = reader.execute("SELECT selection, horizon FROM automation_run_settings WHERE run = ?",
                                       (run["id"],)).fetchone()
                if found:
                    run["selection"], run["horizon"] = found["selection"], found["horizon"]
            standing_cfg = {}
            if has_standing:
                srow = reader.execute(
                    "SELECT settings FROM standing_versions WHERE run = ? ORDER BY version DESC LIMIT 1",
                    (run["id"],),
                ).fetchone()
                if srow and srow[0]:
                    try:
                        standing_cfg = json.loads(srow[0]) or {}
                    except ValueError:
                        standing_cfg = {}
            run["horizon_mode"] = (
                "auto" if standing_cfg.get("horizon_mode") == "auto"
                or (run["selection"] == "auto" and run["horizon"] is None and standing_cfg.get("horizon_mode") != "pinned"
                    and "universe" in standing_cfg)
                else "pinned"
            )
            run["allow_overnight"] = bool(standing_cfg.get(
                "allow_overnight",
                True if run["horizon_mode"] == "auto" else run["horizon"] == "swing",
            ))
            run["focus_map"] = dict((standing_cfg.get("universe") or {}).get("focus") or {})
            held_symbols = []
            if has_positions:
                held_symbols = [
                    r[0] for r in reader.execute(
                        "SELECT DISTINCT symbol FROM automation_positions WHERE run = ? "
                        "AND status IN ('pending', 'open', 'exiting', 'error')",
                        (run["id"],),
                    )
                ]
            run["held_symbols"] = held_symbols
            tickers = [r[0] for r in reader.execute(
                "SELECT ticker FROM run_symbols WHERE run = ? ORDER BY rowid", (run["id"],))] if members else []
            base_symbols = tickers or [run["symbol"]]
            # Owner priority invariant: open positions ALWAYS go first, followed by High -> Normal -> Low focus.
            if held_symbols or run["focus_map"]:
                run["symbols"] = universe.prioritize_symbols(
                    base_symbols, held_symbols=held_symbols, focus_map=run["focus_map"]
                )
            else:
                run["symbols"] = base_symbols
    return runs


def symbol_interval(db_path, run, symbol):
    """Effective candle interval for ``(run, symbol)``: per-symbol selection interval in Auto-Horizon mode, else run interval."""
    if run.get("horizon_mode") == "auto" or (run.get("selection") == "auto" and run.get("horizon") is None):
        from . import strategy_selection
        sel = strategy_selection.current(db_path, run["id"], symbol)
        if sel and sel.get("interval") in SUPPORTED_INTERVALS:
            return sel["interval"]
    return run["interval"]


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


def due_candles(reader, run, symbol, now, *, interval=None):
    """Completed aligned bucket starts in ET regular session that ended by ``now``, end after the run
    started, are still within MAX_DECISION_AGE, and have no job yet. Bounded index range reads only."""
    interval = interval or run["interval"]
    if interval not in INTERVAL_MINUTES:
        return []
    now_utc = now.astimezone(UTC)
    if interval == "1d":
        return _due_daily(reader, run, symbol, now_utc)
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
    # A resumed run never claims a candle that closed before the resume (missed candles are not replayed).
    started = datetime.fromisoformat(max(run["started_at"], run.get("resumed_at") or "")).astimezone(UTC)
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


def _due_daily(reader, run, symbol, now):
    """The previous session's daily candle, due once just after the next regular open (no order can go out when it
    closes). A ticker with an open position is read at the open; an entry waits for the opening quotes to settle and
    pass the Level 1 gate, but no later than DAILY_LATEST so a review still fits inside MAX_DECISION_AGE."""
    from .run_pause import previous_sessions
    bounds, prior = trading_bounds(now, "RTH"), previous_sessions(now)
    if not prior or not bounds or not bounds[0] <= now < bounds[0] + MAX_DECISION_AGE:
        return []
    [(opened, closed)] = prior
    started = datetime.fromisoformat(max(run["started_at"], run.get("resumed_at") or "")).astimezone(UTC)
    if closed <= started or reader.execute(
            """SELECT 1 FROM paper_automation_jobs WHERE book = ? AND strategy = ? AND symbol = ?
               AND interval = '1d' AND candle = ?""",
            (run["book"], run["strategy"], symbol, opened.strftime(_FORMAT))).fetchone():
        return []
    if symbol not in run.get("held_symbols", ()):
        waited = now - bounds[0]
        if waited < DAILY_WAIT or waited < DAILY_LATEST and pa._stock_quote_gate(reader, symbol, now, "1d")[1]:
            return []
    # The daily close must be real: data that stops before the bell would freeze an earlier price as the close.
    return [opened] if _completed_minutes(reader, symbol, closed - timedelta(minutes=5), closed) else []


def awaiting_analysis(reader, run, symbol, now, *, interval=None):
    """Jobs claimed for this run symbol that still need the OpenAI review (fresh candles only)."""
    interval = interval or run["interval"]
    if interval not in INTERVAL_MINUTES:
        return []
    now_utc = now.astimezone(UTC)
    # A daily candle is reviewed at the next open, up to a long weekend after it started.
    span = timedelta(days=12) if interval == "1d" else timedelta(minutes=INTERVAL_MINUTES[interval])
    lower = (now_utc - MAX_DECISION_AGE - span).strftime(_FORMAT)
    rows = reader.execute(
        """SELECT id, run_id, cutoff FROM paper_automation_jobs WHERE book = ? AND strategy = ? AND symbol = ?
           AND interval = ? AND candle >= ? AND status = 'awaiting_capture' AND run_id = ?""",
        (run["book"], run["strategy"], symbol, interval, lower, run["id"]))
    return [dict(row) for row in rows if now_utc - datetime.fromisoformat(row["cutoff"]).astimezone(UTC) <= MAX_DECISION_AGE]


class EntryEngine:
    """One instance per backend process. ``claim_pass`` is synchronous (run it in a worker thread)."""

    def __init__(self, db_path, source="Webull", decide=request_decision, selector=None, target_advisor=None):
        from . import strategy_selection, target_advisor as ta
        self.db_path = db_path
        self.source = source
        self.decide = decide
        self.selector = selector or strategy_selection.SUPERVISOR
        self.target_advisor = target_advisor or ta.SUPERVISOR
        self.attempts = {}
        self.analyzing = set()
        self.last_beat = None
        self.recovery_failures = 0

    def claim_pass(self, now=None):
        """Claim every due candle of every enabled live run. Returns (events, jobs awaiting AI analysis)."""
        from .run_pause import recovery_blocks_entries
        now = now or datetime.now(UTC)
        events, awaiting = [], []
        runs = [run for run in active_runs(self.db_path) if not recovery_blocks_entries(self.db_path, run["id"])]
        live = {run["id"] for run in runs}
        self.attempts = {key: count for key, count in self.attempts.items() if key[0] in live}
        for run in runs:
            for symbol in run["symbols"]:
                sym_interval = symbol_interval(self.db_path, run, symbol)
                with _reader(self.db_path) as reader:
                    due = due_candles(reader, run, symbol, now, interval=sym_interval)
                stopped = False
                for start in due:
                    key = (run["id"], symbol, sym_interval, start)
                    if self.attempts.get(key, 0) >= MAX_ATTEMPTS:
                        continue
                    request = SnapshotRequest(symbol=symbol, interval=sym_interval, timestamp=start,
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
                    if status in ("stopped", "paused"):
                        stopped = True
                        break
                if stopped:
                    break
                with _reader(self.db_path) as reader:
                    awaiting.extend(job for job in awaiting_analysis(reader, run, symbol, now, interval=sym_interval)
                                    if job["id"] not in self.analyzing)
        return events, awaiting

    def heartbeat(self, now=None):
        """Record that the entry engine is alive (short write; detects backend downtime after a restart)."""
        from . import run_pause
        now = now or datetime.now(UTC)
        run_pause.beat(self.db_path, now)
        self.last_beat = now

    def recover(self, now=None):
        """Run the downtime check without ever raising. On failure entries stay blocked, the reason shows in the run
        state and None is returned; ``run`` retries with backoff, so a passing error never needs a restart."""
        from . import run_pause
        try:
            results = self._recover(now)
        except Exception as error:
            self.recovery_failures += 1
            run_pause.block_recovery_entries(self.db_path)
            run_pause.note_recovery(self.db_path, self.recovery_failures, error)
            logger.exception("Automation downtime check failed; entries stay blocked until it passes")
            return None
        self.recovery_failures = 0
        run_pause.clear_recovery(self.db_path)
        return results

    def _recover(self, now=None):
        """Downtime check (Prompt 79 E2): when the engine (re)starts longer than
        run_pause.DOWNTIME_THRESHOLD after its last heartbeat, every running live run gets the deterministic
        feasibility check. A failing run is paused with the reason; a passing run continues with re-seeded strategy
        states and without replaying the candles it missed. Pure Python and SQLite, no model call."""
        from . import run_pause
        now = now or datetime.now(UTC)
        last = self.last_beat if self.last_beat is not None else run_pause.last_beat(self.db_path)
        results = []
        from . import standing
        with _reader(self.db_path) as c:
            # Standing runs rest between sessions. Only a gap that missed no regular-session time is such a rest.
            scheduled_break = standing.armed(c) and last is not None and run_pause.session_minutes(last, now) < (
                run_pause.DOWNTIME_THRESHOLD.total_seconds() / 60)
        if not scheduled_break and last is not None and now - last >= run_pause.DOWNTIME_THRESHOLD:
            results = run_pause.recover_downtime(self.db_path, since=last, now=now)
        self.heartbeat(now)
        return results

    async def checkpoint(self):
        """Save recovery context outside the candle loop."""
        while True:
            await asyncio.sleep(HEARTBEAT_INTERVAL.total_seconds())
            try:
                await asyncio.to_thread(self.heartbeat)
            except Exception:
                logger.exception("Automation heartbeat failed")

    def selection_due(self, now=None):
        """Tier-2 selections due now (cheap, synchronous; run it in a worker thread)."""
        from .run_pause import recovery_blocks_entries
        from . import standing
        now = now or datetime.now(UTC)
        runs = [run for run in active_runs(self.db_path)
                if not recovery_blocks_entries(self.db_path, run["id"])]
        with _reader(self.db_path) as c:
            if standing.armed(c):
                if not standing._session_window(now, 60):
                    return []
                runs = [run for run in runs if c.execute(
                    "SELECT 1 FROM standing_run_days WHERE run=? AND session=?", (run["id"], standing._day(now)),
                ).fetchone()]
                for run in runs:
                    run["standing_session"] = standing._day(now)
                    run["standing_version"] = standing.settings(c, run["id"])[0]
        return self.selector.due(self.db_path, runs, now)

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

        delay = RECOVERY_RETRY_SECONDS
        while self.last_beat is None and await asyncio.to_thread(self.recover) is None:
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECOVERY_RETRY_MAX_SECONDS)
        checkpoint = asyncio.create_task(self.checkpoint())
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
                try:
                    due = await asyncio.to_thread(self.selection_due)
                    self.selector.schedule(self.db_path, due)
                except Exception:
                    logger.exception("Strategy selection scheduling failed")
                try:
                    target_due = await asyncio.to_thread(self.target_advisor.due, self.db_path)
                    self.target_advisor.schedule(self.db_path, target_due)
                except Exception:
                    logger.exception("Profit-target advisor scheduling failed")
                await asyncio.sleep(interval)
        finally:
            checkpoint.cancel()
            for task in tasks:
                task.cancel()
            await asyncio.gather(checkpoint, *tasks, return_exceptions=True)
            await self.selector.shutdown()
            await self.target_advisor.shutdown()


def automation_symbols(db_path):
    """Symbols of enabled live runs, so the backend feeds them without a browser chart open. Paused runs stay fed: the
    exit engine still manages their positions and the resume feasibility check reads fresh data."""
    try:
        return {symbol for run in active_runs(db_path, include_paused=True) for symbol in run["symbols"]}
    except sqlite3.Error:
        return set()
