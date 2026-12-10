"""Schedule reviewed chart decisions and submit them to the local paper ledger."""

import asyncio
from contextlib import closing
from .decisions import get_snapshot
from .scanner import screen
from . import venues, option_strategy, run_handoff
from .risk import risk_level
from datetime import UTC, datetime
import json
import os
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field
import sqlite3

from .chart_capture import MAX_DATA_URL
from .decisions import Interval, ReplayContext, Window, _candle_end, create_snapshot
from .live_feed import SYMBOL
from .observations import DEFAULT_DB_PATH
from .paper import (
    LIVE_BOOK, MAX_DECISION_AGE, _account, _observation, ensure_account,
    has_automation, initialize_paper, is_live_book, position, stamp, submit_order, transaction,
)

STRATEGY_ID = "sma-crossover-v1"
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS mixed_runs(run TEXT PRIMARY KEY)",
    "CREATE TABLE IF NOT EXISTS run_symbols (run TEXT, ticker TEXT, mode TEXT, PRIMARY KEY(run,ticker))",
    "CREATE TABLE IF NOT EXISTS scanner_runs (id TEXT PRIMARY KEY)",
    "CREATE TABLE IF NOT EXISTS scanner_log (job TEXT PRIMARY KEY, evidence TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS paper_automation_runs (
           id TEXT PRIMARY KEY, book TEXT NOT NULL REFERENCES paper_accounts(id),
           symbol TEXT NOT NULL, interval TEXT NOT NULL, strategy TEXT NOT NULL,
           short_window INTEGER NOT NULL, long_window INTEGER NOT NULL,
           started_at TEXT NOT NULL, replay_start TEXT, replay_ceiling INTEGER,
           enabled INTEGER NOT NULL DEFAULT 1, test_mode INTEGER NOT NULL
       )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS one_active_paper_run
       ON paper_automation_runs(book) WHERE enabled = 1""",
    """CREATE TABLE IF NOT EXISTS paper_automation_jobs (
           id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES paper_automation_runs(id),
           book TEXT NOT NULL, symbol TEXT NOT NULL, interval TEXT NOT NULL, strategy TEXT NOT NULL,
           candle TEXT NOT NULL, cutoff TEXT NOT NULL, cursor INTEGER,
           snapshot_id TEXT, decision_id TEXT UNIQUE, order_id INTEGER UNIQUE REFERENCES paper_orders(id),
           status TEXT NOT NULL, reason TEXT,
           UNIQUE(book, strategy, symbol, interval, candle)
       )""",
)


class AutomationStart(BaseModel):
    symbols: list[Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9.-]{0,15}$")]] = Field(default_factory=list, max_length=30)
    mode: Literal["sma", "ema", "rsi", "macd", "openai"] = "openai"
    webull_paper: bool = False
    options: bool = False
    mixed: bool = False
    scanner: bool = False
    symbol: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^\S+$")] = SYMBOL
    interval: Interval = "1m"
    short: Window = 2
    long: Window = 3
    book: UUID | Literal["live"] = LIVE_BOOK
    replay: ReplayContext | None = None


class AutomationAnalysis(BaseModel):
    image_url: Annotated[str | None, Field(max_length=MAX_DATA_URL)] = None
    capture_error: Annotated[str | None, Field(max_length=300)] = None


def _reader(db_path):
    connection = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return closing(connection)


def _run(connection, run_id):
    if has_automation(connection):
        row = connection.execute("SELECT * FROM paper_automation_runs WHERE id = ?", (run_id,)).fetchone()
        if row:
            return row
    raise ValueError("Paper automation run not found.")


def _job(connection, run_id, job_id):
    row = connection.execute(
        "SELECT * FROM paper_automation_jobs WHERE id = ? AND run_id = ?", (job_id, run_id),
    ).fetchone()
    if not row:
        raise ValueError("Paper automation candle not found.")
    return row


def _replay_clock(connection, symbol, context):
    row = _observation(connection, context.cursor, symbol)
    if not row or not context.book or context.cursor > context.through_id:
        raise ValueError("Select an active replay observation for the paper account.")
    if stamp(context.start.astimezone(UTC)) > row["received_at_utc"]:
        raise ValueError("The replay observation is before the selected receipt range.")
    return row["received_at_utc"]


def _stop(connection, run_id, reason):
    connection.execute("UPDATE paper_automation_runs SET enabled = 0 WHERE id = ?", (run_id,))
    connection.execute(
        """UPDATE paper_orders SET status = 'rejected', reason = ? WHERE status = 'pending' AND id IN
           (SELECT order_id FROM paper_automation_jobs WHERE run_id = ?)""", (reason, run_id),
    )
    connection.execute(
        """UPDATE paper_automation_jobs SET status = 'skipped', reason = ?
           WHERE run_id = ? AND status IN ('preparing', 'awaiting_capture', 'analyzing', 'pending')""",
        (reason, run_id),
    )


def stop_previous_runs(db_path):
    with _reader(db_path) as reader:
        if not has_automation(reader):
            return
    with transaction(db_path) as connection:
        for row in connection.execute("SELECT id FROM paper_automation_runs WHERE enabled = 1").fetchall():
            _stop(connection, row["id"], "Backend restarted. Start paper automation again to continue.")


def start_automation(db_path, settings):
    if settings.short >= settings.long:
        raise ValueError("The short SMA window must be smaller than the long window.")
    if settings.scanner and settings.mode != "openai":
        raise ValueError("The AI scanner requires OpenAI + SMA.")
    strategy = STRATEGY_ID if settings.mode in ("sma", "openai") else settings.mode + "-crossover-v1"
    symbol = settings.symbol.upper()
    replay = settings.replay
    symbols = settings.symbols or [symbol]
    if symbol != symbols[0] or len(set(symbols)) != len(symbols):
        raise ValueError("Choose distinct symbols with the primary symbol first.")
    if replay and settings.symbols:
        raise ValueError("Replay uses its recorded symbol.")
    test_mode = os.environ.get("INVEST_PAPER_TEST_MODE") == "1" and db_path.resolve() != DEFAULT_DB_PATH.resolve()
    initialize_paper(db_path)
    with transaction(db_path) as connection:
        for statement in SCHEMA:
            connection.execute(statement)
        started = _replay_clock(connection, symbol, replay) if replay else stamp(datetime.now(UTC))
        book = str(replay.book) if replay else str(settings.book)
        if bool(replay) == is_live_book(connection, book):
            raise ValueError("Choose a paper portfolio for live automation or start a separate replay.")
        venues.schema(connection)
        if settings.webull_paper != bool(venues.linked(connection,book)):
            raise ValueError("Confirm the selected paper destination in Paper Trade automation.")
        if settings.mixed and not settings.options:
            raise ValueError("Mixed trading requires options enabled.")
        if (settings.options or settings.webull_paper) and (replay or settings.mode!="openai"):
            raise ValueError("Options and Webull paper automation require live OpenAI + SMA.")
        ensure_account(connection, book, symbol, replay.cursor if replay else None)
        active = connection.execute("SELECT id FROM paper_automation_runs WHERE book = ? AND enabled = 1", (book,)).fetchone()
        if active:
            _stop(connection, active["id"], "A new automation run replaced this run.")
        run_id = str(uuid4())
        if settings.mixed:
            connection.execute("INSERT INTO mixed_runs VALUES (?)",(run_id,))
        if settings.options:
            connection.execute("INSERT INTO option_runs VALUES (?)",(run_id,))
        connection.executemany("INSERT INTO run_symbols VALUES (?,?,?)",
                               [(run_id, ticker, settings.mode) for ticker in symbols])
        if settings.scanner:
            connection.execute("INSERT INTO scanner_runs VALUES (?)", (run_id,))
        connection.execute(
            """INSERT INTO paper_automation_runs
               (id, book, symbol, interval, strategy, short_window, long_window, started_at,
                replay_start, replay_ceiling, test_mode) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (run_id, book, symbol, settings.interval, strategy, settings.short, settings.long, started,
             stamp(replay.start.astimezone(UTC)) if replay else None, replay.through_id if replay else None,
             int(bool(replay and test_mode))),
        )
    return automation_state(db_path, run_id)


def stop_automation(db_path, run_id):
    with transaction(db_path) as connection:
        _run(connection, run_id)
        _stop(connection, run_id, "Paper automation stopped.")
    return automation_state(db_path, run_id)


def _scope_clock(connection, run, request):
    member = connection.execute("SELECT mode FROM run_symbols WHERE run=? AND ticker=?",
                                (run["id"], request.symbol.upper())).fetchone()
    if not member or (request.interval, request.short, request.long) != (
        run["interval"], run["short_window"], run["long_window"],
    ):
        raise ValueError("The candle must match the current automation symbol, interval, and SMA windows.")
    replay = request.replay
    if run["replay_start"] is None:
        if replay or str(request.book) != run["book"]:
            raise ValueError("The candle belongs to a different paper portfolio.")
        return stamp(datetime.now(UTC))
    if (not replay or str(replay.book) != run["book"] or replay.through_id != run["replay_ceiling"]
            or stamp(replay.start.astimezone(UTC)) != run["replay_start"]):
        raise ValueError("The candle belongs to a different paper replay.")
    if _account(connection, run["book"])["cursor_id"] != replay.cursor:
        raise ValueError("The replay cursor has changed.")
    return _replay_clock(connection, run["symbol"], replay)


def claim_candle(db_path, run_id, request, source):
    if request.chart_session:
        raise ValueError("Retrospective chart analysis cannot drive automation.")
    start = request.timestamp.astimezone(UTC)
    cutoff = stamp(_candle_end(start, request.interval))
    candle = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    with transaction(db_path) as connection:
        run = _run(connection, run_id)
        if not run["enabled"]:
            return {"status": "stopped"}
        clock = _scope_clock(connection, run, request)
        existing = connection.execute(
            """SELECT 1 FROM paper_automation_jobs WHERE book = ? AND strategy = ? AND symbol = ?
               AND interval = ? AND candle = ?""",
            (run["book"], run["strategy"], request.symbol.upper(), run["interval"], candle),
        ).fetchone()
        if existing:
            return {"status": "already_handled"}
        if cutoff > clock or cutoff <= run["started_at"]:
            return {"status": "outside_run"}
        job_id = str(uuid4())
        connection.execute(
            """INSERT INTO paper_automation_jobs
               (id, run_id, book, symbol, interval, strategy, candle, cutoff, cursor, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'preparing')""",
            (job_id, run_id, run["book"], request.symbol.upper(), run["interval"], run["strategy"], candle, cutoff,
             request.replay.cursor if request.replay else None),
        )
        if datetime.fromisoformat(clock) - datetime.fromisoformat(cutoff) > MAX_DECISION_AGE:
            connection.execute("UPDATE paper_automation_jobs SET status = 'skipped', reason = ? WHERE id = ?",
                               ("The candle was already too old for automation.", job_id))
            return {"id": job_id, "status": "skipped"}

        mode = connection.execute("SELECT mode FROM run_symbols WHERE run=? AND ticker=?",
                                  (run_id, request.symbol.upper())).fetchone()[0]
        risk = risk_level(connection, run["book"]) if mode == "openai" and not request.replay else None
        remote=bool(venues.linked(connection,run["book"]))
        options=venues.exists(connection,"option_runs") and bool(connection.execute("SELECT 1 FROM option_runs WHERE run=?",(run_id,)).fetchone())
        mixed=bool(connection.execute("SELECT 1 FROM mixed_runs WHERE run=?",(run_id,)).fetchone())
        previous=run_handoff.previous(connection,run,request.symbol.upper()) if risk is not None else None
        has_contracts=venues.exists(connection,"tickets") and connection.execute("SELECT 1 FROM tickets WHERE book=?",(run["book"],)).fetchone()
    try:
        account=option_strategy.account(db_path,run["book"],request.symbol.upper(),remote) if remote or options or (has_contracts and not request.replay) else None
        snapshot = create_snapshot(db_path, request, source, risk=risk, strategy="sma" if mode == "openai" else mode,
                                   automation_account=account,options=options,mixed=mixed,previous=previous)
    except Exception:
        with transaction(db_path) as connection:
            connection.execute(
                """UPDATE paper_automation_jobs SET status = 'skipped', reason = ?
                   WHERE id = ? AND status = 'preparing'""",
                ("The frozen chart snapshot could not be created.", job_id),
            )
        return {"id": job_id, "status": "skipped"}
    with transaction(db_path) as connection:
        row = connection.execute(
            """UPDATE paper_automation_jobs SET snapshot_id = ?, status = 'awaiting_capture'
               WHERE id = ? AND status = 'preparing' RETURNING id""", (snapshot["id"], job_id),
        ).fetchone()
        if row and mode != "openai":
            return _apply_indicator(connection, run_id, job_id, snapshot, mode.upper())
    return {"id": job_id, "status": "awaiting_capture", "snapshot": snapshot} if row else {"status": "stopped"}


def _apply_indicator(connection, run_id, job_id, snapshot, label):
    run = _run(connection, run_id)
    job = _job(connection, run_id, job_id)
    facts = snapshot["facts"]
    signal = facts.get("signal", facts["sma"])["crossover"]
    if not run["enabled"] or snapshot["missing"] or (facts["market_data"] == "constructed" and not run["test_mode"]):
        _skip(connection, job_id, "Stopped or insufficient eligible evidence.")
    elif not run["replay_start"] and datetime.now(UTC) - datetime.fromisoformat(job["cutoff"]) > MAX_DECISION_AGE:
        _skip(connection, job_id, "Expired signal.")
    elif signal not in ("up", "down"):
        _skip(connection, job_id, f"No {label} crossover.", "no_order")
    elif signal == "down" and not facts["account"]["shares"]:
        _skip(connection, job_id, "Downward crossover while flat.", "no_order")
    else:
        side = "buy" if signal == "up" else "sell"
        qty = facts["order_size"] if side == "buy" else min(facts["sell_size"], facts["account"]["shares"])
        order = submit_order(connection, job["book"], job["symbol"], side, job_id, qty, job["cursor"])
        connection.execute("UPDATE paper_automation_jobs SET order_id=?,status=?,reason=? WHERE id=?",
                           (order["id"], "pending" if order["status"] == "pending" else "skipped",
                            order["reason"] or f"{label} crossed {signal}.", job_id))
    return dict(_job(connection, run_id, job_id))


def _skip(connection, job_id, reason, status="skipped"):
    connection.execute("UPDATE paper_automation_jobs SET status = ?, reason = ? WHERE id = ?",
                       (status, reason, job_id))


def apply_saved_decision(db_path, run_id, job_id, decision_id):
    routed=_apply_saved(db_path,run_id,job_id,decision_id)
    if routed:
        option_strategy.route(db_path,job_id,*routed)


def _apply_saved(db_path,run_id,job_id,decision_id):
    with transaction(db_path) as connection:
        run = _run(connection, run_id)
        job = _job(connection, run_id, job_id)
        if job["decision_id"]:
            return
        row = connection.execute("SELECT decision_json FROM decisions WHERE id = ?", (decision_id,)).fetchone()
        decision = json.loads(row[0]) if row else None
        if not decision or decision["snapshot_id"] != job["snapshot_id"]:
            raise ValueError("The saved decision belongs to a different candle.")
        connection.execute("UPDATE paper_automation_jobs SET decision_id = ? WHERE id = ?", (decision_id, job_id))
        if not run["enabled"] or job["status"] != "analyzing":
            return
        facts = decision["facts"]
        account = facts.get("account") if facts else None
        if not account or (account["book"], facts["symbol"], facts["interval"], facts["candle_timestamp"]) != (
            job["book"], job["symbol"], job["interval"], job["candle"],
        ):
            _skip(connection, job_id, "The decision does not match this paper account and candle.")
            return
        if decision["status"] != "valid" or decision["reviewer"]["answers"].get("verdict") != "accept":
            _skip(connection, job_id, decision["explanation"])
            return
        if not decision["capture"] or decision["visual_comparison"]["status"] != "matches":
            _skip(connection, job_id, "Automation requires matching chart evidence.")
            return
        if facts["market_data"] == "constructed" and not run["test_mode"]:
            _skip(connection, job_id, "Constructed decisions require a disposable replay account.")
            return
        action = decision["proposal"]
        if action in ("hold", "wait"):
            _skip(connection, job_id, f"{action.capitalize()} creates no order.", "no_order")
            return
        test_allowed = bool(run["test_mode"] and facts["market_data"] == "constructed")
        if not decision["eligible_for_paper_order"] and not test_allowed:
            _skip(connection, job_id, "This decision is ineligible for a paper order.")
            return
        if run["replay_start"] is not None:
            if _account(connection, job["book"])["cursor_id"] != job["cursor"]:
                _skip(connection, job_id, "Replay advanced before the decision was reviewed.")
                return
        elif datetime.now(UTC) - datetime.fromisoformat(job["cutoff"]) > MAX_DECISION_AGE:
            _skip(connection, job_id, "The decision expired before the order could be submitted.")
            return
        option_run=venues.exists(connection,"option_runs") and bool(connection.execute("SELECT 1 FROM option_runs WHERE run=?",(run_id,)).fetchone())
        mixed=bool(connection.execute("SELECT 1 FROM mixed_runs WHERE run=?",(run_id,)).fetchone())
        if mixed != bool(facts.get("mixed")) or (not mixed and option_run != ("option_plan" in facts)):
            _skip(connection,job_id,"Instrument does not match this run.")
            return
        if "option_plan" in facts or venues.linked(connection,job["book"]):
            connection.execute("UPDATE paper_automation_jobs SET status='routing' WHERE id=?",(job_id,))
            return facts,action,decision["quantity"]
        order = submit_order(connection, job["book"], job["symbol"], action, decision_id,
                             decision["quantity"], job["cursor"])
        connection.execute("UPDATE paper_automation_jobs SET order_id = ?, status = ?, reason = ? WHERE id = ?",
                           (order["id"], "pending" if order["status"] == "pending" else "skipped",
                            order["reason"], job_id))


def analyze_candle(db_path, run_id, job_id, request, decide):
    with transaction(db_path) as connection:
        run = _run(connection, run_id)
        job = _job(connection, run_id, job_id)
        if not run["enabled"] or job["status"] != "awaiting_capture":
            return dict(job)
        if not request.image_url:
            _skip(connection, job_id, request.capture_error or "The chart PNG was unavailable.")
            return dict(_job(connection, run_id, job_id))
        connection.execute("UPDATE paper_automation_jobs SET status = 'analyzing' WHERE id = ?", (job_id,))
        scan = _uses_scanner(connection, run_id)
    try:
        if scan:
            try:
                selected, evidence = asyncio.run(screen(get_snapshot(db_path, job["snapshot_id"])))
            except Exception:
                selected, evidence = False, "Scanner unavailable or invalid reply. No chart review."
            with transaction(db_path) as connection:
                current = _job(connection, run_id, job_id)
                stopped = not _run(connection, run_id)["enabled"] or current["status"] != "analyzing"
                connection.execute("INSERT INTO scanner_log VALUES (?, ?)",
                                   (job_id, ("Late result after stop. " if stopped else "") + evidence))
                if stopped:
                    return dict(current)
                if not selected:
                    _skip(connection, job_id, evidence)
                    return dict(_job(connection, run_id, job_id))
        decision = decide(db_path, job["snapshot_id"], image_url=request.image_url)
        apply_saved_decision(db_path, run_id, job_id, decision["id"])
    except Exception as exc:
        import traceback
        frame=traceback.extract_tb(exc.__traceback__)[-1]
        detail=f"Analysis interrupted ({type(exc).__name__} in {frame.name}, line {frame.lineno}). Check order history."
        with transaction(db_path) as connection:
            if _job(connection, run_id, job_id)["status"] == "analyzing":
                _skip(connection, job_id, detail)
        raise ValueError(detail) from None
    with _reader(db_path) as connection:
        return dict(_job(connection, run_id, job_id))


def _uses_scanner(connection, run_id):
    # Historical runs can be opened before the first new run creates scanner tables.
    return bool(connection.execute("SELECT 1 FROM sqlite_master WHERE name='scanner_runs'").fetchone()
                and connection.execute("SELECT 1 FROM scanner_runs WHERE id=?", (run_id,)).fetchone())


def automation_state(db_path, run_id):
    with _reader(db_path) as connection, connection:
        connection.execute("BEGIN")
        run = _run(connection, run_id)
        account = position(connection, run["book"], run["symbol"])
        jobs = []
        scanner = _uses_scanner(connection, run_id)
        has_decisions = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'decisions'"
        ).fetchone()
        rows = connection.execute(
            """SELECT j.*, f.price AS fill_price, f.executed_at, f.observation_id, o.action, o.quantity
               FROM paper_automation_jobs j LEFT JOIN paper_orders o ON o.id = j.order_id
               LEFT JOIN paper_fills f ON f.order_id = o.id WHERE j.run_id = ? ORDER BY j.rowid DESC LIMIT 50""",
            (run_id,),
        ).fetchall()
        for row in rows:
            job = dict(row)
            if scanner:
                entry = connection.execute("SELECT evidence FROM scanner_log WHERE job=?", (job["id"],)).fetchone()
                job["scanner"] = entry[0] if entry else None
            if has_decisions and job["decision_id"]:
                data, = connection.execute("SELECT decision_json FROM decisions WHERE id = ?", (job["decision_id"],)).fetchone()
                decision = json.loads(data)
                job["handoff"]=(decision.get("facts") or {}).get("handoff")
                decision_calls = {
                    role: decision_role["called_at"]
                    for role in ("analyst", "reviewer")
                    if (decision_role := decision.get(role, {})).get("called_at")
                }
                job.update(proposal=decision["proposal"], verdict=decision["reviewer"]["answers"].get("verdict"),
                           crossover=(decision["facts"] or {}).get("sma", {}).get("crossover"),
                           analysis_status=decision["status"], explanation=decision["explanation"],
                           capture=decision["capture"], provider=decision["provider"], decision_calls=decision_calls)
            if not job["decision_id"] and job["snapshot_id"]:
                saved = connection.execute("SELECT snapshot_json FROM decision_snapshots WHERE id=?",
                                           (job["snapshot_id"],)).fetchone()
                if saved:
                    facts = json.loads(saved[0])["facts"]
                    signal = facts.get("signal", facts["sma"])
                    job["crossover"] = signal["crossover"]
                    if "explanation" in signal:
                        job["explanation"] = signal["explanation"]
            jobs.append(job)
    return {"run": dict(run, scanner=scanner), "account": {"cash": account["cash"], "shares": account["shares"]}, "jobs": jobs}
