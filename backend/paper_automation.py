"""Schedule reviewed chart decisions and submit them to the local paper ledger."""

import asyncio
from contextlib import closing
from .decisions import authorizing_signal, get_snapshot, request_decision
from .scanner import screen
from . import chart_render, venues, option_chain, option_strategy, run_handoff
from .risk import risk_level
from datetime import UTC, datetime, timedelta
import json
import os
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, field_validator, model_validator
import sqlite3

from .chart_capture import MAX_DATA_URL
from .decisions import Interval, ReplayContext, Window, _candle_end, create_snapshot
from .live_feed import SYMBOL
from .observations import DEFAULT_DB_PATH
from .paper import (
    LIVE_BOOK, MAX_DECISION_AGE, _account, _observation, ensure_account,
    has_automation, is_live_book, position, stamp, submit_order, transaction,
)

STRATEGY_ID = "sma-crossover-v1"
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
    # Wave 2: None keeps the mode-based behavior. Names come from GET /api/automation/options.
    strategy: Annotated[str, Field(min_length=1, max_length=40)] | None = None
    # News: "auto" (default) lets the backend decide per symbol whether recent news is material (Tier 2,
    # cached); "off" never fetches. ignore_news is the legacy flag: true maps to off, false to auto.
    news_mode: Literal["auto", "off"] | None = None
    ignore_news: bool | None = None
    supervisor: bool = False
    # Explicit opt-in for server-side chart rendering in headless OpenAI runs (adds image token cost).
    chart_image: bool = False
    risk_overrides: dict[str, float] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _resolve_news(self):
        if self.news_mode is None:
            self.news_mode = "off" if self.ignore_news else "auto"
        self.ignore_news = self.news_mode == "off"
        return self

    @field_validator("strategy")
    @classmethod
    def _known_strategy(cls, value):
        return None if value is None else resolve_strategy(value)

    @field_validator("risk_overrides", mode="before")
    @classmethod
    def _bounded_overrides(cls, value):
        return validate_overrides(value)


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
    """Startup recovery. Replay runs are browser-stepped, so they stop. Live runs resume under the backend entry
    engine (automation_engine.py); only their interrupted in-flight candles are closed out."""
    with _reader(db_path) as reader:
        if not has_automation(reader):
            return
    with transaction(db_path) as connection:
        for row in connection.execute("SELECT id, replay_start FROM paper_automation_runs WHERE enabled = 1").fetchall():
            if row["replay_start"] is not None:
                _stop(connection, row["id"], "Backend restarted. Start paper automation again to continue.")
                continue
            connection.execute(
                """UPDATE paper_automation_jobs SET status = 'skipped', reason = ?
                   WHERE run_id = ? AND status IN ('preparing', 'awaiting_capture', 'analyzing')""",
                ("Backend restarted while this candle was in progress. The run resumed with the next candle.",
                 row["id"]),
            )


def active_run(db_path, book):
    """automation_state of the enabled live run for a portfolio, or None. Lets the page reattach after reload."""
    with _reader(db_path) as reader:
        if not has_automation(reader):
            return None
        row = reader.execute("SELECT id FROM paper_automation_runs WHERE book = ? AND enabled = 1 "
                             "AND replay_start IS NULL", (book,)).fetchone()
    return automation_state(db_path, row["id"]) if row else None


def start_automation(db_path, settings):
    mode, chosen = _mode_for(settings)
    settings = settings.model_copy(update={"mode": mode})
    if settings.short >= settings.long:
        raise ValueError("The short SMA window must be smaller than the long window.")
    if settings.scanner and settings.mode != "openai":
        raise ValueError("The AI scanner requires OpenAI + SMA.")
    if is_combined(chosen):
        strategy = chosen.lower().replace(" ", "") + "-v1"
    else:
        strategy = STRATEGY_ID if settings.mode in ("sma", "openai") else settings.mode + "-crossover-v1"
    symbol = settings.symbol.upper()
    replay = settings.replay
    symbols = settings.symbols or [symbol]
    if symbol != symbols[0] or len(set(symbols)) != len(symbols):
        raise ValueError("Choose distinct symbols with the primary symbol first.")
    if replay and settings.symbols:
        raise ValueError("Replay uses its recorded symbol.")
    test_mode = os.environ.get("INVEST_PAPER_TEST_MODE") == "1" and db_path.resolve() != DEFAULT_DB_PATH.resolve()
    with transaction(db_path) as connection:
        started = _replay_clock(connection, symbol, replay) if replay else stamp(datetime.now(UTC))
        book = str(replay.book) if replay else str(settings.book)
        if bool(replay) == is_live_book(connection, book):
            raise ValueError("Choose a paper portfolio for live automation or start a separate replay.")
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
        overrides = dict(settings.risk_overrides)
        chart_image = int(bool(settings.chart_image and settings.mode == "openai"))
        connection.execute(
            """INSERT INTO automation_run_settings
               (run, strategy, ignore_news, supervisor, allow_0dte, risk_overrides, chart_image)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (run_id, chosen, int(settings.news_mode == "off"), int(settings.supervisor),
             int(bool(overrides.get("allow_0dte"))), json.dumps(overrides), chart_image),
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
        cfg = _settings(connection, run_id)
        level = risk_level(connection, run["book"]) if cfg else None
        prior_signal = _previous_signal(connection, run_id, request.symbol.upper()) if cfg else None
        local_basis = portfolio_equity(connection, run["book"]) if cfg and not request.replay and not remote else None
    try:
        account=option_strategy.account(db_path,run["book"],request.symbol.upper(),remote) if remote or options or (has_contracts and not request.replay) else None
        basis = (_remote_basis(account) if remote else local_basis) if cfg and not request.replay else None
        # Runs with settings build option_plan in _enrich so allow_0dte and risk overrides reach the candidate.
        snapshot = create_snapshot(db_path, request, source, risk=risk, strategy="sma" if mode == "openai" else mode,
                                   automation_account=account,options=options and not cfg,mixed=mixed,previous=previous,
                                   news_mode=cfg["news_mode"] if cfg else None,
                                   supervisor=cfg["supervisor"] if cfg else None)
        record, crossover = _enrich(db_path, snapshot, cfg, mode=mode, options=options, level=level,
                                    previous=prior_signal, basis=basis,
                                    live=not request.replay) if cfg else (None, None)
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
        if row and record:
            _store_signal(connection, run_id, request.symbol.upper(), record)
        if row and mode != "openai":
            combined = bool(cfg) and is_combined(cfg["strategy"])
            return _apply_indicator(connection, run_id, job_id, snapshot, cfg["strategy"] if combined else mode.upper(),
                                    cfg=cfg, level=level, crossover=crossover if combined else None,
                                    combined=combined)
    return {"id": job_id, "status": "awaiting_capture", "snapshot": snapshot} if row else {"status": "stopped"}


def _apply_indicator(connection, run_id, job_id, snapshot, label, *, cfg=None, level=None, crossover=None,
                     combined=False):
    run = _run(connection, run_id)
    job = _job(connection, run_id, job_id)
    facts = snapshot["facts"]
    signal = crossover if combined else facts.get("signal", facts["sma"])["crossover"]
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
        # Replay runs (browser-stepped, legacy) keep the configured sizes. Live runs size by risk.
        qty = facts["order_size"] if side == "buy" else min(facts["sell_size"], facts["account"]["shares"])
        entry = None
        live = bool(cfg) and run["replay_start"] is None
        if live and side == "sell":
            qty = _exit_quantity(connection, run_id, job["symbol"], facts["account"]["shares"])
        if live and side == "buy":
            if _managed(connection, run_id, job["symbol"]):
                _skip(connection, job_id, "Already holding a position managed by the exit engine.", "no_order")
                return dict(_job(connection, run_id, job_id))
            qty, entry = _stock_entry(snapshot, cfg, level)
            if not qty:
                _skip(connection, job_id, entry, "no_order")
                return dict(_job(connection, run_id, job_id))
        order = submit_order(connection, job["book"], job["symbol"], side, job_id, qty, job["cursor"])
        connection.execute("UPDATE paper_automation_jobs SET order_id=?,status=?,reason=? WHERE id=?",
                           (order["id"], "pending" if order["status"] == "pending" else "skipped",
                            order["reason"] or f"{label} {'signalled' if combined else 'crossed'} {signal}.", job_id))
        if entry and order["status"] == "pending":
            _insert_position(connection, run, job, code=job["symbol"], instrument="stock", venue="local",
                             quantity=qty, entry_price=facts["close"], plan=entry["plan"], sizing=entry["sizing"],
                             gates=entry["gates"], order_id=order["id"])
    return dict(_job(connection, run_id, job_id))


def _skip(connection, job_id, reason, status="skipped"):
    connection.execute("UPDATE paper_automation_jobs SET status = ?, reason = ? WHERE id = ?",
                       (status, reason, job_id))


def apply_saved_decision(db_path, run_id, job_id, decision_id):
    routed=_apply_saved(db_path,run_id,job_id,decision_id)
    if routed:
        option_strategy.route(db_path,job_id,*routed)
        _record_routed_entry(db_path, run_id, job_id)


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
        # A chart image is optional (server-side entries send structured facts only). When one was supplied,
        # the model's visual reading must still match the Python-calculated crossover.
        if decision["capture"] and (decision["visual_comparison"] or {}).get("status") != "matches":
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
        cfg = _settings(connection, run_id)
        quantity, entry = decision["quantity"], None
        if cfg and action == "buy" and run["replay_start"] is None:
            if _managed(connection, run_id, job["symbol"]):
                _skip(connection, job_id, "Already holding a position managed by the exit engine.", "no_order")
                return
            quantity, entry = _stock_entry(_snapshot(connection, job["snapshot_id"]), cfg,
                                           risk_level(connection, job["book"]))
            if not quantity:
                _skip(connection, job_id, entry, "no_order")
                return
        order = submit_order(connection, job["book"], job["symbol"], action, decision_id,
                             quantity, job["cursor"])
        connection.execute("UPDATE paper_automation_jobs SET order_id = ?, status = ?, reason = ? WHERE id = ?",
                           (order["id"], "pending" if order["status"] == "pending" else "skipped",
                            order["reason"], job_id))
        if entry and order["status"] == "pending":
            _insert_position(connection, run, job, code=job["symbol"], instrument="stock", venue="local",
                             quantity=quantity, entry_price=facts["close"], plan=entry["plan"],
                             sizing=entry["sizing"], gates=entry["gates"], order_id=order["id"])


def _job_mode(connection, run, symbol):
    if venues.exists(connection, "run_symbols"):
        row = connection.execute(
            "SELECT mode FROM run_symbols WHERE run = ? AND ticker = ?", (run["id"], symbol),
        ).fetchone()
        if row:
            return row[0]
    return "openai" if run["strategy"] == STRATEGY_ID else None


async def _render_server_capture(snapshot):
    """Render a tagged server PNG only when rendered_evidence matches frozen facts; else None (facts only)."""
    if not snapshot:
        return None
    evidence = chart_render.rendered_evidence(snapshot)
    if not (evidence.get("readable") and evidence.get("matches_facts")):
        return None
    try:
        return await chart_render.render_snapshot_capture_async(snapshot)
    except ValueError:
        return None


def _mark_capture_source(db_path, decision_id, source):
    """Record capture provenance (e.g. source='server') on the stored decision without touching decisions.py."""
    with transaction(db_path) as connection:
        row = connection.execute("SELECT decision_json FROM decisions WHERE id = ?", (decision_id,)).fetchone()
        if not row:
            return
        decision = json.loads(row[0])
        capture = decision.get("capture")
        if isinstance(capture, dict):
            capture["source"] = source
            connection.execute("UPDATE decisions SET decision_json = ? WHERE id = ?",
                               (json.dumps(decision), decision_id))


async def _prewarm_news_async(snapshot):
    """Evaluate news relevance over pooled async httpx2 clients before request_decision runs."""
    if not snapshot or snapshot.get("missing"):
        return
    from . import news
    stored = snapshot.get("ai_policy") or {}
    mode = stored.get("news_mode") if stored.get("news_mode") in news.NEWS_MODES else news.resolve_news_mode(
        None, None if stored.get("ignore_news") is None else bool(stored["ignore_news"]),
    )
    if mode != "auto":
        return
    facts = snapshot.get("facts") or {}
    direction, _ = authorizing_signal(facts)
    account = facts.get("account") or {}
    context = {
        "interval": facts.get("interval"),
        "signal": direction or "none",
        "position": "holding" if account.get("shares") else "flat",
    }
    await news.decision_news_async(facts.get("symbol"), news_mode="auto", context=context)


def _begin_analysis(db_path, run_id, job_id, request):
    with transaction(db_path) as connection:
        run = _run(connection, run_id)
        job = _job(connection, run_id, job_id)
        if not run["enabled"] or job["status"] != "awaiting_capture":
            return dict(job), None
        if not request.image_url and request.capture_error:
            _skip(connection, job_id, request.capture_error)
            return dict(_job(connection, run_id, job_id)), None
        connection.execute("UPDATE paper_automation_jobs SET status = 'analyzing' WHERE id = ?", (job_id,))
        scan = _uses_scanner(connection, run_id)
        cfg = _settings(connection, run_id)
        mode = _job_mode(connection, run, job["symbol"])
        want_chart = (
            request.image_url is None and not request.capture_error
            and mode == "openai" and bool(cfg and cfg.get("chart_image"))
        )
        return dict(job), {"scan": scan, "want_chart": want_chart, "mode": mode}


def _record_scan_result(db_path, run_id, job_id, selected, evidence):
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
    return None


def _call_decide(decide, db_path, snapshot_id, image_url):
    if decide is request_decision:
        from . import news
        return decide(db_path, snapshot_id, image_url=image_url, news_judge=news.judge_relevance)
    return decide(db_path, snapshot_id, image_url=image_url)


def _fail_analysis(db_path, run_id, job_id, exc):
    import traceback
    frame = traceback.extract_tb(exc.__traceback__)[-1]
    detail = f"Analysis interrupted ({type(exc).__name__} in {frame.name}, line {frame.lineno}). Check order history."
    with transaction(db_path) as connection:
        if _job(connection, run_id, job_id)["status"] == "analyzing":
            _skip(connection, job_id, detail)
    return detail


def analyze_candle(db_path, run_id, job_id, request, decide):
    job, state = _begin_analysis(db_path, run_id, job_id, request)
    if state is None:
        return job
    try:
        snapshot = None
        if state["scan"]:
            snapshot = get_snapshot(db_path, job["snapshot_id"])
            try:
                selected, evidence = asyncio.run(screen(snapshot))
            except Exception:
                selected, evidence = False, "Scanner unavailable or invalid reply. No chart review."
            early = _record_scan_result(db_path, run_id, job_id, selected, evidence)
            if early is not None:
                return early
        image_url = request.image_url
        capture_source = None
        if state["want_chart"]:
            snapshot = snapshot or get_snapshot(db_path, job["snapshot_id"])
            rendered = asyncio.run(_render_server_capture(snapshot))
            if rendered:
                image_url = rendered
                capture_source = "server"
        decision = _call_decide(decide, db_path, job["snapshot_id"], image_url)
        if capture_source and isinstance(decision.get("capture"), dict):
            _mark_capture_source(db_path, decision["id"], capture_source)
        apply_saved_decision(db_path, run_id, job_id, decision["id"])
    except Exception as exc:
        raise ValueError(_fail_analysis(db_path, run_id, job_id, exc)) from None
    with _reader(db_path) as connection:
        return dict(_job(connection, run_id, job_id))


async def analyze_candle_async(db_path, run_id, job_id, request, decide):
    """Async variant for EntryEngine: runs chart rendering and news relevance via pooled async httpx2."""
    job, state = await asyncio.to_thread(_begin_analysis, db_path, run_id, job_id, request)
    if state is None:
        return job
    try:
        snapshot = None
        if state["scan"]:
            snapshot = await asyncio.to_thread(get_snapshot, db_path, job["snapshot_id"])
            try:
                selected, evidence = await screen(snapshot)
            except Exception:
                selected, evidence = False, "Scanner unavailable or invalid reply. No chart review."
            early = await asyncio.to_thread(_record_scan_result, db_path, run_id, job_id, selected, evidence)
            if early is not None:
                return early
        image_url = request.image_url
        capture_source = None
        if state["want_chart"]:
            snapshot = snapshot or await asyncio.to_thread(get_snapshot, db_path, job["snapshot_id"])
            rendered = await _render_server_capture(snapshot)
            if rendered:
                image_url = rendered
                capture_source = "server"
        if decide is request_decision:
            snapshot = snapshot or await asyncio.to_thread(get_snapshot, db_path, job["snapshot_id"])
            await _prewarm_news_async(snapshot)
        decision = await asyncio.to_thread(_call_decide, decide, db_path, job["snapshot_id"], image_url)
        if capture_source and isinstance(decision.get("capture"), dict):
            await asyncio.to_thread(_mark_capture_source, db_path, decision["id"], capture_source)
        await asyncio.to_thread(apply_saved_decision, db_path, run_id, job_id, decision["id"])
    except Exception as exc:
        detail = await asyncio.to_thread(_fail_analysis, db_path, run_id, job_id, exc)
        raise ValueError(detail) from None
    def _read_final():
        with _reader(db_path) as connection:
            return dict(_job(connection, run_id, job_id))
    return await asyncio.to_thread(_read_final)


def _uses_scanner(connection, run_id):
    # Historical runs can be opened before the first new run creates scanner tables.
    return bool(connection.execute("SELECT 1 FROM sqlite_master WHERE name='scanner_runs'").fetchone()
                and connection.execute("SELECT 1 FROM scanner_runs WHERE id=?", (run_id,)).fetchone())


def automation_state(db_path, run_id):
    with _reader(db_path) as connection, connection:
        connection.execute("BEGIN")
        run = _run(connection, run_id)
        account = position(connection, run["book"], run["symbol"])
        jobs, latest_news = [], {}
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
                if decision.get("news"):
                    job["news"] = {k: decision["news"].get(k) for k in ("mode", "used", "status", "reason", "count",
                                                                        "category", "horizon", "cached")}
                    latest_news.setdefault(job["symbol"], dict(job["news"], candle=job["candle"]))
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
        extra = _wave2_state(connection, run, latest_news)
    return {"run": dict(run, scanner=scanner, **extra["run"]),
            "account": {"cash": account["cash"], "shares": account["shares"]}, "jobs": jobs, **extra["state"]}


# ---------------------------------------------------------------------------
# Wave 2: run settings, risk overrides, deterministic strategy signals and the
# Tier 1 exit engine. Everything below is pure Python with no LLM calls. Exits
# run from a backend task (main.py lifespan), never from the browser.
# ---------------------------------------------------------------------------

from dataclasses import fields as _dc_fields, replace as _dc_replace
from decimal import Decimal
import math
import time as _time

from . import indicators, risk as risk_rules
from .paper import _last_trade, _live_candles, holdings as paper_holdings

MODE_STRATEGIES = {
    "sma": ("SMA crossover", "Buys an upward and sells a downward crossover of two completed-candle SMAs."),
    "ema": ("EMA crossover", "Buys and sells when the short EMA crosses the long EMA on completed candles."),
    "rsi": ("RSI (14)", "Buys a cross back above 30 and sells a cross below 70 on completed candles."),
    "macd": ("MACD histogram", "Buys and sells on MACD (12, 26, 9) histogram zero crossings."),
    "ai": ("OpenAI + SMA", "An OpenAI analyst and reviewer check the chart, the SMA crossover and the account."),
}
_COMPONENT_LABELS = {"rsi": "RSI", "ema_cross": "EMA cross", "vwap": "VWAP", "macd": "MACD", "orb": "Opening range",
                     "adx": "ADX", "sma_cross": "SMA cross"}

_OPTION_LIMIT_KEYS = ("max_spread_abs", "max_spread_pct", "min_bid_size", "min_ask_size", "min_volume",
                      "min_open_interest", "max_quote_age_ms", "max_spot_skew_ms")


def _risk_bounds():
    """key -> (default, low, high, kind). Liquidity keys can only tighten the risk.py defaults."""
    ex, zx = option_strategy.EXIT_DEFAULTS, option_strategy.ZERO_DTE_EXIT_DEFAULTS
    bounds = {
        "risk_pct": (risk_rules.RISK_PCT["balanced"], 0.001, 0.05, "float"),
        "max_contracts": (0, 0, 100, "int"),
        "allow_0dte": (0, 0, 1, "bool"),
        "option_stop_pct": (ex["stop_pct"], 0.05, 0.9, "float"),
        "option_take_profit_pct": (ex["take_profit_pct"], 0.0, 5.0, "float"),
        "option_trail_pct": (ex["trail_pct"], 0.0, 0.9, "float"),
        "zero_dte_stop_pct": (zx["stop_pct"], 0.05, 0.9, "float"),
        "zero_dte_take_profit_pct": (zx["take_profit_pct"], 0.0, 5.0, "float"),
        "zero_dte_trail_pct": (zx["trail_pct"], 0.0, 0.9, "float"),
        "stock_stop_atr_mult": (1.5, 0.25, 10.0, "float"),
        "stock_stop_pct": (0.01, 0.001, 0.25, "float"),
        "stock_take_profit_r": (2.0, 0.0, 20.0, "float"),
        "stock_slippage": (0.01, 0.0, 1.0, "float"),
        "max_position_pct": (risk_rules.DEFAULT_MAX_POSITION_PCT, 0.01, 1.0, "float"),
        "reduce_fraction": (risk_rules.DEFAULT_REDUCE_FRACTION, 0.05, 1.0, "float"),
        "stock_trail_atr_mult": (1.0, 0.0, 10.0, "float"),
        "atr_period": (14, 2, 100, "int"),
    }
    limits = risk_rules.OPTION_LIMITS
    for key in _OPTION_LIMIT_KEYS:
        default = getattr(limits, key)
        kind = "float" if isinstance(default, float) else "int"
        bounds[key] = (default, 0, default, kind) if key.startswith("max_") else (default, default, default * 1000, kind)
    return bounds


RISK_BOUNDS = _risk_bounds()
RISK_DEFAULTS = {key: value[0] for key, value in RISK_BOUNDS.items()}


def validate_overrides(value):
    """Reject unknown keys and non-numeric values; clamp everything else into RISK_BOUNDS."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("risk_overrides must be an object of numbers.")
    if len(value) > len(RISK_BOUNDS):
        raise ValueError("Too many risk overrides.")
    out = {}
    for key, raw in value.items():
        if key not in RISK_BOUNDS:
            raise ValueError(f"Unknown risk override: {str(key)[:40]}.")
        _, low, high, kind = RISK_BOUNDS[key]
        if isinstance(raw, bool):
            number = float(raw)
        elif isinstance(raw, (int, float)):
            number = float(raw)
        else:
            raise ValueError(f"Risk override {key} must be a number.")
        if not math.isfinite(number):
            raise ValueError(f"Risk override {key} must be finite.")
        number = min(max(number, low), high)
        out[key] = int(round(number)) if kind in ("int", "bool") else number
    return out


def effective_risk(overrides, level="balanced"):
    """Defaults with overrides applied. risk_pct falls back to the portfolio risk level when not overridden."""
    merged = dict(RISK_DEFAULTS, **(overrides or {}))
    if "risk_pct" not in (overrides or {}):
        merged["risk_pct"] = risk_rules.RISK_PCT.get(level or "balanced", risk_rules.RISK_PCT["balanced"])
    return merged


def _combined_names():
    return [item["name"] for item in indicators.list_strategies()]


def resolve_strategy(name):
    """Canonical strategy name: a mode key (sma, ema, rsi, macd, ai) or a registered combined strategy."""
    key = str(name).strip()
    low = key.lower()
    if low in ("ai", "openai"):
        return "ai"
    if low in MODE_STRATEGIES:
        return low
    compact = key.upper().replace(" ", "")
    for registered in _combined_names():
        if registered.replace(" ", "").upper() == compact:
            return registered
    raise ValueError(f"Unknown strategy: {key[:40]}.")


def is_combined(name):
    return bool(name) and name not in MODE_STRATEGIES


def strategy_options():
    """Payload for GET /api/automation/options."""
    from . import news
    strategies = [{"name": key, "label": label, "description": text, "kind": "ai" if key == "ai" else "indicator"}
                  for key, (label, text) in MODE_STRATEGIES.items()]
    for item in indicators.list_strategies():
        parts = [_COMPONENT_LABELS.get(c, c) for c in item["components"]]
        rule = "all components agree" if item["agreement"] == "all_agree" else \
            f"weighted vote reaches {item['threshold']:g}"
        text = f"Combines {', '.join(parts)}; trades when {rule}."
        if item.get("regime_filter"):
            text += " Trades only in a trending regime."
        strategies.append({"name": item["name"], "label": item["name"], "description": text, "kind": "combined"})
    return {"strategies": strategies, "risk_defaults": dict(RISK_DEFAULTS), "news_available": news.configured(),
            "news_modes": list(news.NEWS_MODES), "news_mode_default": news.DEFAULT_NEWS_MODE,
            "ignore_news_default": news.DEFAULT_NEWS_MODE == "off",
            "chart_image_default": False,
            "intervals": ["1m", "5m", "15m", "1h"], "interval_default": "1m",
            "risk_pct_by_level": dict(risk_rules.RISK_PCT)}


def _mode_for(settings):
    """(mode, canonical strategy) for a start request. None strategy keeps the requested mode."""
    if settings.strategy is None:
        return settings.mode, ("ai" if settings.mode == "openai" else settings.mode)
    name = settings.strategy
    if name == "ai":
        return "openai", name
    if name in MODE_STRATEGIES:
        return name, name
    # Combined strategies run deterministically, or under the AI supervisor when requested with OpenAI.
    return ("openai" if settings.supervisor and settings.mode == "openai" else "sma"), name


def _settings(connection, run_id):
    if not venues.exists(connection, "automation_run_settings"):
        return None
    row = connection.execute("SELECT * FROM automation_run_settings WHERE run=?", (run_id,)).fetchone()
    if not row:
        return None
    # The ignore_news column stores the news mode: 1 = off, 0 = auto.
    chart_image = bool(row["chart_image"]) if "chart_image" in row.keys() else False
    return dict(strategy=row["strategy"], ignore_news=bool(row["ignore_news"]),
                news_mode="off" if row["ignore_news"] else "auto", supervisor=bool(row["supervisor"]),
                allow_0dte=bool(row["allow_0dte"]), chart_image=chart_image,
                risk_overrides=json.loads(row["risk_overrides"]))


# --- Strategy signals -------------------------------------------------------

def _edge(signal, previous):
    """Combined strategies emit a state (+1/0/-1). Orders follow only a change into +1 or -1."""
    if signal == 1 and previous != 1:
        return "up"
    if signal == -1 and previous != -1:
        return "down"
    return None


def _signal_record(result, candle):
    votes = [{"name": name, "signal": vote.get("signal", 0), "weight": vote.get("weight"),
              "confidence": vote.get("confidence"), "ready": vote.get("ready"), "regime": vote.get("regime"),
              "reason": vote.get("reason")} for name, vote in result["votes"].items()]
    return {"strategy": result["strategy"], "signal": int(result["signal"]), "score": round(float(result["score"]), 6),
            "regime": result.get("regime", "unknown"), "ready": bool(result["ready"]), "votes": votes,
            "reasons": list(result["reasons"]), "candle": candle}


def _mode_record(mode, facts):
    """Signal record for the existing SMA/EMA/RSI/MACD/AI modes, read from the frozen facts."""
    if mode in ("sma", "openai") or "signal" not in facts:
        sma = facts["sma"]
        crossover, ready = sma["crossover"], None not in (sma["short"], sma["long"])
        reasons = [f"SMA ({sma['short_window']}) {sma['short']} and SMA ({sma['long_window']}) {sma['long']}; "
                   f"crossover {crossover or 'none'}."]
        name = "ai" if mode == "openai" else "sma"
    else:
        signal = facts["signal"]
        crossover, ready, reasons, name = signal.get("crossover"), signal.get("ready", True), \
            [signal.get("explanation", "")], mode
    value = 1 if crossover == "up" else -1 if crossover == "down" else 0
    return {"strategy": name, "signal": value, "score": float(value), "regime": "unknown", "ready": bool(ready),
            "votes": [], "reasons": reasons, "candle": facts["candle_timestamp"], "crossover": crossover}


def _tightened(base, overrides):
    """Liquidity limits from overrides, never looser than ``base`` (OPTION_LIMITS or ZERO_DTE_LIMITS)."""
    changes = {}
    for f in _dc_fields(base):
        if f.name not in overrides or f.name not in _OPTION_LIMIT_KEYS:
            continue
        current, wanted = getattr(base, f.name), overrides[f.name]
        value = min(current, wanted) if f.name.startswith("max_") else max(current, wanted)
        changes[f.name] = type(current)(value)
    return _dc_replace(base, **changes) if changes else base


def _option_plan(db_path, facts, cfg, level, crossover, now=None):
    """option_strategy.candidate with the run's allow_0dte, risk_pct, max_contracts, position cap and exits."""
    now = now or datetime.now(UTC)
    o = effective_risk(cfg["risk_overrides"], level)
    view = dict(facts, allow_0dte=cfg["allow_0dte"], risk_pct=o["risk_pct"], max_contracts=o["max_contracts"] or None,
                max_position_pct=o["max_position_pct"],
                option_exits={"stop_pct": o["option_stop_pct"], "take_profit_pct": o["option_take_profit_pct"] or None,
                              "trail_pct": o["option_trail_pct"] or None})
    if is_combined(cfg["strategy"]):
        view["sma"] = dict(facts["sma"], crossover=crossover)
    try:
        plan = option_strategy.candidate(db_path, view, now)
    except Exception:
        return {"reason": "Option data unavailable. Skip this candle."}
    if plan.get("action") != "buy" or not plan.get("exit_plan"):
        return plan
    zero = bool(plan.get("zero_dte"))
    base = risk_rules.ZERO_DTE_LIMITS if zero else risk_rules.OPTION_LIMITS
    limits = _tightened(base, cfg["risk_overrides"])
    if limits != base:
        spot_ms = ((plan.get("gates") or {}).get("metrics") or {}).get("spot_time_ms")
        gate = risk_rules.entry_gates(plan["quote"], now=now, spot_time_ms=spot_ms, limits=limits)
        if not gate.ok:
            return {"reason": "The contract failed the run's liquidity overrides: " + ", ".join(gate.codes) + ".",
                    "gates": gate.to_dict()}
        plan["gates"] = gate.to_dict()
    if zero:
        account = facts["account"]
        price = Decimal(plan["limit"])
        sized = option_strategy.size_and_plan(
            plan["quote"], price, account["value"], risk_pct=o["risk_pct"], now=now,
            buying_power=min(Decimal(str(account["cash"])), Decimal(str(account["option_power"]))),
            max_contracts=o["max_contracts"] or None, max_position_pct=o["max_position_pct"],
            exits={"stop_pct": o["zero_dte_stop_pct"], "take_profit_pct": o["zero_dte_take_profit_pct"] or None,
                   "trail_pct": o["zero_dte_trail_pct"] or None})
        if sized["quantity"] <= 0:
            return {"reason": "Risk budget is smaller than one 0DTE contract's stop loss.", "sizing": sized["sizing"]}
        plan.update(quantity=sized["quantity"], premium=str(price * 100 * sized["quantity"]),
                    exit_plan=sized["exit_plan"].to_dict(), sizing=sized["sizing"])
    return plan


def _enrich(db_path, snapshot, cfg, *, mode, options, level, previous, basis=None, live=False):
    """Evaluate the run's strategy on completed bars and store run policy plus the risk-sizing plan in the
    frozen snapshot facts. Live runs get facts["sizing"] (quantity, dollars at risk, stop distance)."""
    facts = snapshot["facts"]
    name = cfg["strategy"]
    crossover = None
    if is_combined(name):
        candle = facts["candle_timestamp"]
        bars = [c for c in snapshot["candles"] if c["timestamp"] <= candle]
        record = _signal_record(indicators.evaluate_strategy(name, bars), candle)
        crossover = record["crossover"] = _edge(record["signal"], previous)
        facts["strategy_signal"] = {k: record[k] for k in ("strategy", "signal", "score", "regime", "ready", "crossover")}
        facts.setdefault("signals", {})[name] = dict(facts["strategy_signal"])
        if mode != "openai":
            snapshot["missing"] = [m for m in snapshot["missing"] if m != "both completed-candle SMAs"]
    else:
        record = _mode_record(mode, facts)
    facts.update(allow_0dte=cfg["allow_0dte"], risk_overrides=cfg["risk_overrides"], news_mode=cfg["news_mode"])
    if live:
        o = effective_risk(cfg["risk_overrides"], level)
        facts.update(risk_level=level or "balanced", risk_pct=o["risk_pct"])
        if basis:
            facts["sizing_basis"] = basis
        if facts.get("close") and facts.get("account"):
            try:
                facts["sizing"] = _stock_sizing(snapshot, cfg, level)[0]
            except Exception:
                facts["sizing"] = {"quantity": 0, "reason": "Risk sizing unavailable for this candle.",
                                   "reduce_fraction": o["reduce_fraction"]}
    if options:
        facts["option_plan"] = _option_plan(db_path, facts, cfg, level, crossover)
    if live and isinstance(facts.get("option_plan"), dict) and facts["option_plan"].get("sizing"):
        record["option_sizing"] = facts["option_plan"]["sizing"]
    if live and facts.get("sizing"):
        record["sizing"] = facts["sizing"]
    with transaction(db_path) as connection:
        connection.execute("UPDATE decision_snapshots SET snapshot_json=? WHERE id=?",
                           (json.dumps(snapshot), snapshot["id"]))
    return record, crossover


def _store_signal(connection, run_id, symbol, record):
    connection.execute(
        """INSERT INTO automation_signals VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(run, symbol) DO UPDATE SET candle=excluded.candle, signal=excluded.signal,
           signal_json=excluded.signal_json WHERE excluded.candle >= automation_signals.candle""",
        (run_id, symbol, record["candle"], record["signal"], json.dumps(record)))


def _previous_signal(connection, run_id, symbol):
    row = connection.execute("SELECT signal FROM automation_signals WHERE run=? AND symbol=?",
                             (run_id, symbol)).fetchone()
    return row[0] if row else None


# --- Entries: sizing, exit plans and managed positions ------------------------

def _managed(connection, run_id, symbol):
    return connection.execute(
        "SELECT 1 FROM automation_positions WHERE run=? AND symbol=? AND status IN ('pending','open','exiting')",
        (run_id, symbol)).fetchone() is not None


def portfolio_equity(connection, book):
    """Current local equity: cash plus every stock position at its latest recorded trade (cost basis when
    unpriced) plus local option contracts at their mark. Indexed lookups only; no history scans."""
    account = _account(connection, book)
    if not account:
        return None
    cash = Decimal(str(account["cash"]))
    equity, held, unpriced = cash, {}, []
    for item in paper_holdings(connection, book):
        trade = _last_trade(connection, item["symbol"])
        price = Decimal(str(trade["price"])) if trade and trade["price"] is not None else None
        notional = price * item["shares"] if price is not None else Decimal(str(item["cost_basis"]))
        if price is None:
            unpriced.append(item["symbol"])
        equity += notional
        held[item["symbol"]] = held.get(item["symbol"], Decimal(0)) + notional
    if venues.exists(connection, "contracts") and not venues.linked(connection, book):
        for code, qty, mark, basis in connection.execute(
                "SELECT code, qty, mark, basis FROM contracts WHERE book=? AND qty>0", (book,)):
            value = Decimal(str(mark if mark is not None else basis or 0)) * risk_rules.OPTION_MULTIPLIER * qty
            equity += value
            try:
                underlying = option_chain.contract(code)["underlying"]
            except Exception:
                underlying = code
            held[underlying] = held.get(underlying, Decimal(0)) + value
    return {"equity": str(equity), "cash": str(cash), "held": {k: str(v) for k, v in held.items()},
            "source": "Local marks" + (f" (cost basis for {', '.join(unpriced)})" if unpriced else "")}


def _remote_basis(account):
    """Sizing basis from a synced broker paper account (option_strategy.account)."""
    if not account or account.get("value") is None:
        return None
    held = {}
    for p in account.get("positions") or []:
        if p.get("value") is not None:
            held[p["symbol"]] = str(Decimal(str(p["value"])))
    return {"equity": str(account["value"]), "cash": str(account["cash"]), "held": held,
            "source": account.get("venue") or "Broker paper account"}


def _stock_sizing(snapshot, cfg, level):
    """(sizing, distance, trail, atr) for a long stock entry at the candle close. Pure over frozen facts.

    Stop: ATR multiple (percent fallback). Quantity: risk.size_entry from portfolio equity, risk percent, stop
    distance and slippage, capped by cash and max_position_pct of equity. Never a fixed share count.
    """
    facts = snapshot["facts"]
    o = effective_risk(cfg["risk_overrides"], level)
    close = float(facts["close"])
    candle = facts["candle_timestamp"]
    bars = [c for c in snapshot["candles"] if c["timestamp"] <= candle]
    atr = risk_rules.average_true_range([c["high"] for c in bars], [c["low"] for c in bars],
                                        [c["close"] for c in bars], int(o["atr_period"]))
    distance, basis_kind = risk_rules.atr_stop_distance(atr, o["stock_stop_atr_mult"]), "atr"
    if not distance or distance >= close:
        distance, basis_kind = close * o["stock_stop_pct"], "pct"
    trail = risk_rules.atr_stop_distance(atr, o["stock_trail_atr_mult"]) if atr and o["stock_trail_atr_mult"] else None
    account = facts["account"]
    basis = facts.get("sizing_basis") or {}
    cash = Decimal(str(basis.get("cash", account["cash"])))
    if basis.get("equity") is not None:
        equity = Decimal(str(basis["equity"]))
    elif account.get("value") is not None:
        equity = Decimal(str(account["value"]))
    else:
        equity = cash + Decimal(int(account.get("shares") or 0)) * Decimal(str(close))
    held = (basis.get("held") or {}).get(facts.get("symbol"))
    if held is None:
        held = Decimal(int(account.get("shares") or 0)) * Decimal(str(close))
    sizing = risk_rules.size_entry(equity, o["risk_pct"], round(distance, 6), price=close, cash=cash,
                                   slippage=o["stock_slippage"], multiplier=risk_rules.STOCK_MULTIPLIER,
                                   max_position_pct=o["max_position_pct"], held_notional=held)
    sizing.update(instrument="stock", stop_basis=basis_kind, atr=None if atr is None else round(atr, 6),
                  stop_distance=round(distance, 6), max_loss=sizing["dollars_at_risk"], risk_level=level,
                  reduce_fraction=o["reduce_fraction"], held_notional=str(held),
                  equity_source=basis.get("source") or "Snapshot account")
    return sizing, distance, trail, atr


def _stock_entry(snapshot, cfg, level, order_size=None):
    """(quantity, entry) for a long stock entry: ATR stop (pct fallback), R take-profit, ATR trail.

    Quantity is risk-based (see _stock_sizing). ``order_size`` is accepted for compatibility and ignored.
    Returns (0, reason) when nothing can be bought within risk, cash or the position cap.
    """
    sizing, distance, trail, _ = _stock_sizing(snapshot, cfg, level)
    qty = sizing["quantity"]
    if qty <= 0:
        return 0, sizing["reason"] or "Risk sizing allows no shares for this entry."
    o = effective_risk(cfg["risk_overrides"], level)
    close = float(snapshot["facts"]["close"])
    plan = risk_rules.build_exit_plan(close, stop_distance=distance, take_profit_r=o["stock_take_profit_r"] or None,
                                      trail_distance=trail)
    gates = {"ok": True, "reasons": [], "evaluated": False,
             "note": "Stock observations carry trade prices only; NBBO gates apply to option entries."}
    return qty, {"plan": plan, "sizing": sizing, "gates": gates}


def _exit_quantity(connection, run_id, symbol, shares):
    """Shares a deterministic sell signal closes: the managed position quantity when one exists (capped by what
    is held), otherwise the whole held position. Never a fixed count."""
    row = connection.execute(
        "SELECT sum(quantity) FROM automation_positions WHERE run=? AND symbol=? AND instrument='stock' "
        "AND status IN ('open','exiting')", (run_id, symbol)).fetchone() if venues.exists(
            connection, "automation_positions") else None
    managed = int(row[0]) if row and row[0] else 0
    return min(managed, int(shares)) if managed else int(shares)


def _insert_position(connection, run, job, *, code, instrument, venue, quantity, entry_price, plan, sizing, gates,
                     order_id=None, ref=None, opened_at=None):
    plan = plan if isinstance(plan, dict) else plan.to_dict()
    connection.execute(
        """INSERT INTO automation_positions (id, run, book, symbol, code, instrument, venue, quantity, entry_price,
           exit_plan, high_water, sizing, gates, entry_job, entry_order, entry_ref, created_at, opened_at, status)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (uuid4().hex, run["id"], run["book"], job["symbol"], code, instrument, venue, int(quantity), str(entry_price),
         json.dumps(plan), float(entry_price) if opened_at else None, json.dumps(sizing), json.dumps(gates),
         job["id"], order_id, ref, stamp(datetime.now(UTC)), opened_at, "open" if opened_at else "pending"))


def _rebase(plan, instrument, fill):
    """Move a provisional exit plan to the actual fill: options scale (percent rules), stocks shift (ATR rules)."""
    plan = risk_rules.ExitPlan.from_dict(plan) if isinstance(plan, dict) else plan
    fill = float(fill)
    if not fill or abs(fill - plan.entry_price) < 1e-9:
        return plan
    if instrument == "option":
        ratio = fill / plan.entry_price
        move = lambda v: None if v is None else round(v * ratio, 10)
        trail = move(plan.trail_distance)
    else:
        delta = fill - plan.entry_price
        move = lambda v: None if v is None else round(v + delta, 10)
        trail = plan.trail_distance
    return _dc_replace(plan, entry_price=fill, stop_loss=max(0.01, move(plan.stop_loss)),
                       take_profit=move(plan.take_profit), trail_distance=trail)


def _snapshot(connection, snapshot_id):
    row = connection.execute("SELECT snapshot_json FROM decision_snapshots WHERE id=?", (snapshot_id,)).fetchone()
    return json.loads(row[0]) if row else None


def _record_routed_entry(db_path, run_id, job_id):
    """After option_strategy.route: track a BUY ticket (local option fill or Webull paper submission)."""
    with transaction(db_path) as c:
        cfg = _settings(c, run_id)
        if not cfg or not venues.exists(c, "tickets"):
            return
        run, job = _run(c, run_id), _job(c, run_id, job_id)
        ticket = c.execute("SELECT * FROM tickets WHERE job=?", (job_id,)).fetchone()
        if run["replay_start"] or not ticket or ticket["side"] != "BUY" or ticket["status"] in TERMINAL_TICKET:
            return
        snapshot = _snapshot(c, job["snapshot_id"])
        if not snapshot:
            return
        facts = snapshot["facts"]
        plan = facts.get("option_plan") or {}
        venue = "webull" if venues.linked(c, run["book"]) else "local"
        if plan.get("code") == ticket["code"] and plan.get("exit_plan"):
            instrument, exit_plan, sizing, gates = "option", plan["exit_plan"], plan.get("sizing", {}), plan.get("gates") or {}
        else:
            qty, entry = _stock_entry(snapshot, cfg, risk_level(c, run["book"]))
            if not qty:
                return
            instrument, exit_plan, sizing, gates = "stock", entry["plan"], entry["sizing"], entry["gates"]
        filled = ticket["status"] == "filled"
        if filled:
            exit_plan = _rebase(exit_plan, instrument, ticket["price"])
        _insert_position(c, run, job, code=ticket["code"], instrument=instrument, venue=venue, quantity=ticket["qty"],
                         entry_price=ticket["price"], plan=exit_plan, sizing=sizing, gates=gates, ref=ticket["id"],
                         opened_at=stamp(datetime.now(UTC)) if filled else None)


# --- Tier 1 exit engine -----------------------------------------------------

TERMINAL_TICKET = ("cancelled", "canceled", "rejected", "expired", "failed")
OPTION_POLL_SECONDS = 5.0
EXIT_RETRY_SECONDS = 10.0
MAX_EXIT_ATTEMPTS = 10
EXIT_QUOTE_MAX_AGE_MS = 60_000   # older option quotes never move stops, targets, trails or the high-water mark
FORCED_EXITS = ("time_cutoff", "zero_dte_flatten")
_option_polled = {}


def _live_option_quote(q, now):
    """True when an option quote may drive price-based exits: real-time (not delayed, not the 15-minute
    Webull sandbox) and stamped within EXIT_QUOTE_MAX_AGE_MS of now."""
    if not q or q.get("delayed") or (q.get("delay") or 0) > 0 or q.get("source") == option_chain.SANDBOX:
        return False
    stamp = q.get("quote_time_ms") or q.get("time")
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not math.isfinite(stamp) or stamp <= 0:
        return False
    age = now.timestamp() * 1000 - stamp
    return -EXIT_QUOTE_MAX_AGE_MS <= age <= EXIT_QUOTE_MAX_AGE_MS


def _option_quotes(db_path, codes, fetcher):
    if not codes:
        return {}
    if fetcher is not None:
        return fetcher(codes) or {}
    clock = _time.monotonic()
    due = [c for c in codes if clock - _option_polled.get(c, 0) >= OPTION_POLL_SECONDS]
    if not due:
        return {}
    for code in due:
        _option_polled[code] = clock
    try:
        return option_chain.quotes(db_path, due)
    except Exception:
        return {}


def _update(c, position_id, expected, **values):
    names = ", ".join(f"{k}=?" for k in values)
    return c.execute(f"UPDATE automation_positions SET {names} WHERE id=? AND status=? RETURNING id",
                     (*values.values(), position_id, expected)).fetchone()


def _activate(db_path, row, now):
    """pending -> open at the actual fill, or cancelled if the entry order was rejected."""
    with transaction(db_path) as c:
        fill = None
        if row["entry_order"] is not None:
            order = c.execute("""SELECT o.status, o.reason, f.price, f.executed_at FROM paper_orders o
                                 LEFT JOIN paper_fills f ON f.order_id=o.id WHERE o.id=?""",
                              (row["entry_order"],)).fetchone()
            if order and order["status"] == "filled":
                fill = (order["price"], order["executed_at"])
            elif not order or order["status"] == "rejected":
                _update(c, row["id"], "pending", status="cancelled", closed_at=stamp(now),
                        note=(order["reason"] if order else None) or "Entry order was not filled.")
                return "cancelled"
        elif row["entry_ref"]:
            ticket = c.execute("SELECT status, price FROM tickets WHERE id=?", (row["entry_ref"],)).fetchone()
            if ticket and ticket["status"] == "filled":
                fill = (ticket["price"], stamp(now))
            elif not ticket or ticket["status"] in TERMINAL_TICKET:
                _update(c, row["id"], "pending", status="cancelled", closed_at=stamp(now),
                        note="Entry ticket " + (ticket["status"] if ticket else "missing") + ".")
                return "cancelled"
        if not fill:
            return None
        plan = _rebase(json.loads(row["exit_plan"]), row["instrument"], fill[0])
        _update(c, row["id"], "pending", status="open", entry_price=str(fill[0]), exit_plan=json.dumps(plan.to_dict()),
                high_water=float(fill[0]), opened_at=fill[1])
        return "open"


def _held(c, row):
    """Quantity still held for a local position; None when the venue is remote."""
    if row["venue"] != "local":
        return None
    if row["instrument"] == "stock":
        account = position(c, row["book"], row["code"])
        return int(account["shares"]) if account else 0
    held = c.execute("SELECT qty FROM contracts WHERE book=? AND code=?", (row["book"], row["code"])).fetchone() \
        if venues.exists(c, "contracts") else None
    return int(held[0]) if held else 0


def _settle_exit(db_path, row, now):
    """exiting -> closed when the SELL filled; back to open (retry) or error when it failed."""
    with transaction(db_path) as c:
        status, price, reason = None, None, None
        if row["exit_order"] is not None:
            order = c.execute("""SELECT o.status, o.reason, f.price FROM paper_orders o
                                 LEFT JOIN paper_fills f ON f.order_id=o.id WHERE o.id=?""",
                              (row["exit_order"],)).fetchone()
            status, price, reason = (order["status"], order["price"], order["reason"]) if order else ("rejected", None, None)
        elif row["exit_ref"]:
            ticket = c.execute("SELECT status, price FROM tickets WHERE id=?", (row["exit_ref"],)).fetchone()
            status = ticket["status"] if ticket else "rejected"
            price = ticket["price"] if ticket else None
            status = "rejected" if status in TERMINAL_TICKET else status
        else:
            return None
        if status == "filled":
            held = _held(c, row)
            if held:
                # Partial exit (quantity changed underneath): keep managing the remainder.
                _update(c, row["id"], "exiting", status="open", quantity=held, exit_order=None, exit_ref=None,
                        note=f"Exited part at {price}; {held} remain.")
                return "partial"
            _update(c, row["id"], "exiting", status="closed", exit_price=None if price is None else str(price),
                    closed_at=stamp(now))
            return "closed"
        if status == "rejected":
            _exit_failed(c, row["id"], row["exit_attempts"], reason or "Exit order was rejected.")
            return "failed"
    return None


def _exit_failed(c, position_id, attempts, reason):
    final = attempts >= MAX_EXIT_ATTEMPTS
    _update(c, position_id, "exiting", status="error" if final else "open", exit_order=None, exit_ref=None,
            note=("Exit failed; manual action required: " if final else "Exit retry pending: ") + str(reason)[:300])


def _plan_of(row):
    return risk_rules.ExitPlan.from_dict(json.loads(row["exit_plan"]))


def _zero_dte(row, plan, now):
    if plan.zero_dte:
        return True
    if row["instrument"] == "option":
        return risk_rules.is_zero_dte(option_chain.contract(row["code"])["expiry"], now)
    return False


def _evaluate(db_path, row, now, quotes):
    """Run risk.evaluate_exit over new completed bars and the latest quote. Returns (decision, high_water, last_bar)."""
    plan = _plan_of(row)
    water, last_bar = row["high_water"], row["last_bar"]
    if _zero_dte(row, plan, now) and risk_rules.zero_dte_phase(now) != "open":
        return risk_rules.ExitDecision("exit", "zero_dte_flatten", None, water, plan.stop_loss), water, last_bar
    if row["instrument"] == "option":
        q = quotes.get(row["code"])
        # Delayed or stale quotes never trigger stops/targets/trails; time cutoffs and 0DTE flatten still apply.
        if _live_option_quote(q, now):
            bar = {"bid": q.get("bid"), "ask": q.get("ask"), "last": q.get("last") or q.get("price"),
                   "quote_time_ms": q.get("quote_time_ms") or q.get("time")}
            decision = option_strategy.exit_check(plan, bar, now=now, high_water=water)
            return risk_rules.ExitDecision(**decision), decision["high_water"], last_bar
        if plan.time_cutoff and now >= plan.time_cutoff:
            return risk_rules.ExitDecision("exit", "time_cutoff", None, water, plan.stop_loss), water, last_bar
        return None, water, last_bar
    opened = datetime.fromisoformat(row["opened_at"])
    first = (opened.replace(second=0, microsecond=0) + timedelta(minutes=1))
    first_key = first.strftime("%Y-%m-%dT%H:%M:%SZ")
    latest_closed = now.replace(second=0, microsecond=0) - timedelta(minutes=1)
    if latest_closed >= first and (last_bar is None or latest_closed.strftime("%Y-%m-%dT%H:%M:%SZ") > last_bar):
        for item in _live_candles(db_path, row["code"], now):
            candle = item["candle"]
            if not item["ended"] or candle["timestamp"] < first_key or (last_bar and candle["timestamp"] <= last_bar):
                continue
            result = risk_rules.evaluate_exit(plan, candle, high_water=water)
            water, last_bar = result.high_water, candle["timestamp"]
            if result.action == "exit":
                return result, water, last_bar
    with _reader(db_path) as reader:
        trade = _last_trade(reader, row["code"])
    if trade and trade["price"] is not None and trade["source_time_ms"] >= int(opened.timestamp() * 1000):
        result = risk_rules.evaluate_exit(plan, {"last": trade["price"], "time": trade["source_time_ms"]},
                                          now=now, high_water=water)
        return result, result.high_water, last_bar
    return None, water, last_bar


def _exit_price(db_path, row, quotes, reason=None, now=None):
    if row["instrument"] == "option":
        q = quotes.get(row["code"]) or option_chain.quotes(db_path, [row["code"]]).get(row["code"])
        if reason not in FORCED_EXITS and not _live_option_quote(q, now or datetime.now(UTC)):
            return None   # a price-based exit never routes at a delayed or stale bid
        bid = (q or {}).get("bid")
        return Decimal(str(bid)).quantize(Decimal(".01"), rounding="ROUND_DOWN") if bid else None
    with _reader(db_path) as reader:
        trade = _last_trade(reader, row["code"])
    if not trade or trade["price"] is None:
        return None
    # Marketable sell limit for the Webull paper venue.
    return (Decimal(str(trade["price"])) * Decimal("0.995")).quantize(Decimal(".01"), rounding="ROUND_DOWN")


def _route_exit(db_path, row, decision, quotes, submit, now):
    """Claim the position (open -> exiting) and route exactly one SELL for the held quantity."""
    note = f"{decision.reason} at {decision.price}" if decision.price is not None else str(decision.reason)
    with transaction(db_path) as c:
        claimed = c.execute(
            """UPDATE automation_positions SET status='exiting', exit_reason=?, exit_at=?, note=?,
               exit_attempts=exit_attempts+1 WHERE id=? AND status='open' RETURNING exit_attempts""",
            (decision.reason, stamp(now), note, row["id"])).fetchone()
        if not claimed:
            return None
        attempts = claimed[0]
        held = _held(c, row)
        qty = row["quantity"] if held is None else min(row["quantity"], held)
        if qty <= 0:
            _update(c, row["id"], "exiting", status="closed", closed_at=stamp(now),
                    note="Nothing left to sell when the exit triggered.")
            return "closed"
        if row["instrument"] == "stock" and row["venue"] == "local":
            order = submit_order(c, row["book"], row["code"], "sell", f"exit-{row['id']}-{attempts}", qty, None)
            if order["status"] == "pending":
                _update(c, row["id"], "exiting", exit_order=order["id"])
                return "submitted"
            _exit_failed(c, row["id"], attempts, order["reason"])
            return "failed"
    ref = uuid4().hex
    try:
        limit = _exit_price(db_path, row, quotes, decision.reason, now)
        if limit is None or limit <= 0:
            raise ValueError("No executable exit price.")
        status, reason = submit(db_path, row["book"], row["code"], row["instrument"] == "option", "SELL", qty, limit, ref)
    except Exception as exc:
        with transaction(db_path) as c:
            _exit_failed(c, row["id"], attempts, str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
        return "failed"
    with transaction(db_path) as c:
        _update(c, row["id"], "exiting", exit_ref=ref, note=f"{note}; {reason}"[:400])
    settled = _settle_exit(db_path, dict(row, status="exiting", exit_ref=ref, exit_order=None,
                                         exit_attempts=attempts), now)
    return settled or status


def monitor_exits(db_path, *, now=None, option_quotes=None, submit=None):
    """One Tier 1 pass over managed positions: activate fills, settle exits, evaluate stops/targets/time and
    force-flatten 0DTE from 15:30 ET. Called every few seconds by the backend engine task. Returns events."""
    now = now or datetime.now(UTC)
    submit = submit or venues.submit
    with _reader(db_path) as reader:
        if not venues.exists(reader, "automation_positions"):
            return []
        rows = [dict(r) for r in reader.execute(
            """SELECT * FROM automation_positions WHERE status IN ('pending', 'open', 'exiting')
               ORDER BY created_at""")]
    events = []
    active = []
    for row in rows:
        try:
            if row["status"] == "pending":
                result = _activate(db_path, row, now)
                if result:
                    events.append((row["id"], result))
            elif row["status"] == "exiting":
                result = _settle_exit(db_path, row, now)
                if result:
                    events.append((row["id"], result))
            else:
                if row["exit_at"] and (now - datetime.fromisoformat(row["exit_at"])).total_seconds() < EXIT_RETRY_SECONDS:
                    continue
                active.append(row)
        except Exception:
            events.append((row["id"], "error"))
    quotes = _option_quotes(db_path, sorted({r["code"] for r in active if r["instrument"] == "option"}), option_quotes)
    for row in active:
        try:
            with _reader(db_path) as reader:
                held = _held(reader, row)
            if held is not None and held < row["quantity"]:
                with transaction(db_path) as c:
                    if held == 0:
                        _update(c, row["id"], "open", status="closed", closed_at=stamp(now), exit_reason="position_closed",
                                note="Closed outside the exit engine (strategy sell or manual order).")
                        events.append((row["id"], "closed"))
                        continue
                    _update(c, row["id"], "open", quantity=held)
                row["quantity"] = held
            decision, water, last_bar = _evaluate(db_path, row, now, quotes)
            if (water, last_bar) != (row["high_water"], row["last_bar"]):
                with transaction(db_path) as c:
                    _update(c, row["id"], "open", high_water=water, last_bar=last_bar)
            if decision is not None and decision.action == "exit":
                events.append((row["id"], decision.reason, _route_exit(db_path, row, decision, quotes, submit, now)))
        except Exception:
            events.append((row["id"], "error"))
    return events


async def run_exit_engine(db_path, interval=2.0):
    """Backend task (main.py lifespan). Never runs in the browser."""
    import logging
    while True:
        try:
            await asyncio.to_thread(monitor_exits, db_path)
        except Exception:
            logging.getLogger(__name__).exception("Automation exit engine pass failed")
        await asyncio.sleep(interval)


# --- State --------------------------------------------------------------------

ACTIVE_POSITION = ("pending", "open", "exiting", "error")


def _flatten_at(row, plan):
    if row["instrument"] != "option":
        return None
    expiry = option_chain.contract(row["code"])["expiry"]
    if plan.get("zero_dte") or expiry == risk_rules.to_eastern(datetime.now(UTC)).date().isoformat():
        return risk_rules.flatten_time(expiry).isoformat()
    return None


def _public_position(row):
    plan = json.loads(row["exit_plan"])
    sizing = json.loads(row["sizing"])
    gates = json.loads(row["gates"])
    water = row["high_water"]
    active_stop = plan["stop_loss"]
    if plan.get("trail_distance") and water is not None:
        active_stop = max(active_stop, round(water - plan["trail_distance"], 10))
    return {
        "id": row["id"], "symbol": row["symbol"], "code": row["code"], "instrument": row["instrument"],
        "venue": row["venue"], "quantity": row["quantity"], "entry_price": row["entry_price"], "status": row["status"],
        "high_water": water, "active_stop": active_stop, "opened_at": row["opened_at"], "last_bar": row["last_bar"],
        "exit_plan": {k: plan.get(k) for k in ("stop_loss", "take_profit", "trail_distance", "time_cutoff", "zero_dte")},
        "sizing": dict(sizing, risk_quantity=sizing.get("risk_quantity"), max_loss=sizing.get("max_loss")),
        "gates": {"ok": bool(gates.get("ok", True)), "reasons": list(gates.get("reasons", [])),
                  **{k: v for k, v in gates.items() if k not in ("ok", "reasons")}},
        "flatten_at": _flatten_at(row, plan), "exit_reason": row["exit_reason"], "exit_price": row["exit_price"],
        "closed_at": row["closed_at"], "note": row["note"],
    }


def _news_note(policy, mode, latest):
    """One-line per-symbol news status for run insights."""
    if latest:
        return latest
    if policy["news_mode"] == "off":
        return {"mode": "off", "used": False, "status": "off", "reason": "News is off for this run (Advanced settings)."}
    if mode != "openai":
        return {"mode": "auto", "used": False, "status": "not_applicable",
                "reason": "Deterministic strategy: no AI decision, so news is not consulted."}
    return {"mode": "auto", "used": False, "status": "pending",
            "reason": "Checked automatically at the next AI decision."}


def _wave2_state(connection, run, latest_news=None):
    """Per-symbol signals, sizing and news use, managed positions with exit plans and the run's AI/risk policy."""
    from . import news
    run_id = run["id"]
    cfg = _settings(connection, run_id)
    members = connection.execute("SELECT ticker, mode FROM run_symbols WHERE run=? ORDER BY rowid",
                                 (run_id,)).fetchall() if venues.exists(connection, "run_symbols") else []
    if not members:
        members = [(run["symbol"], "openai" if run["strategy"] == STRATEGY_ID else None)]
    signals = {}
    if venues.exists(connection, "automation_signals"):
        signals = {r["symbol"]: json.loads(r["signal_json"]) for r in connection.execute(
            "SELECT symbol, signal_json FROM automation_signals WHERE run=?", (run_id,))}
    positions, exits = [], []
    if venues.exists(connection, "automation_positions"):
        for row in connection.execute(
                "SELECT * FROM automation_positions WHERE run=? ORDER BY created_at DESC LIMIT 60", (run_id,)):
            item = _public_position(row)
            (positions if row["status"] in ACTIVE_POSITION else exits).append(item)
    if cfg:
        policy = dict(strategy=cfg["strategy"], news_mode=cfg["news_mode"], ignore_news=cfg["ignore_news"],
                      supervisor=cfg["supervisor"], allow_0dte=cfg["allow_0dte"],
                      chart_image=cfg["chart_image"], risk_overrides=cfg["risk_overrides"])
    else:
        mode = members[0][1] if members else None
        legacy = news.resolve_news_mode(None, None)
        policy = dict(strategy="ai" if mode in ("openai", None) else mode, news_mode=legacy,
                      ignore_news=legacy == "off", supervisor=False, allow_0dte=False,
                      chart_image=False, risk_overrides={})
    flatten = sorted(p["flatten_at"] for p in positions if p["flatten_at"] and p["status"] != "error")
    latest_news = latest_news or {}
    symbols = []
    for ticker, mode in members:
        record = signals.get(ticker) or {}
        symbols.append({"symbol": ticker, "mode": mode, "signal": signals.get(ticker),
                        "sizing": record.get("option_sizing") or record.get("sizing"),
                        "news": _news_note(policy, mode, latest_news.get(ticker))})
    gates = next((p["gates"] for p in positions), None)
    sizing = next((p["sizing"] for p in positions), None)
    news_used = [s["symbol"] for s in symbols if s["news"].get("used")]
    level = risk_level(connection, run["book"]) if venues.exists(connection, "paper_risk") else "balanced"
    state = dict(policy, symbols=symbols, signals={s["symbol"]: s["signal"] for s in symbols}, positions=positions,
                 news_used=news_used,
                 exits=exits[:20], flatten_at=flatten[0] if flatten else None, gates=gates, sizing=sizing,
                 risk_level=level, risk_effective=effective_risk(policy["risk_overrides"], level))
    # run["strategy"] stays the stored strategy id (the desk labels it); the chosen name is run["strategy_name"].
    run_policy = {("strategy_name" if k == "strategy" else k): v for k, v in policy.items()}
    return {"run": run_policy, "state": state}
