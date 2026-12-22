"""Schedule reviewed chart decisions and submit them to the local paper ledger."""

import asyncio
from contextlib import closing
from .decisions import authorizing_signal, get_snapshot, request_decision
from .scanner import reducing_actions, screen
from . import chart_render, exits, venues, option_chain, option_strategy, run_handoff, scanner_exit, scanner_membership, signal_params, ticker_ranking, universe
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
AUTO_STRATEGY_ID = "auto-select-v1"
AUTO = "auto"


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
    # Wave 7: optional trading horizon and exit profile (backend/exits.py). Without a horizon the run keeps the
    # fixed ATR stop / R target / trail exits. gate_acknowledged records that the owner started a strategy that
    # did not pass the strategy gate.
    horizon: Literal["scalp", "intraday", "swing"] | None = None
    horizon_mode: Literal["auto", "pinned"] | None = None
    allow_overnight: bool | None = None
    option_expiry_cutoff: Literal["day_before"] | None = None
    small_portfolio_options_override: bool = False
    universe: dict | None = None
    exit_profile: dict | None = None
    gate_acknowledged: bool | None = None
    # Strategy params from a recommendation (sweep shape, e.g. {"rsi": {"period": 7}}) or flat shape.
    params: dict | None = None
    # Prompt 78 E: "auto" lets Tier 2 pick 1-3 strategies per ticker (strategy_selection.py); the desk always sends it.
    # ai_review (default on for auto) puts the AI analyst/reviewer over any active strategy's Python signal.
    # confirmed: {symbol: strategy} the owner confirmed from the failing/untested proposal shown before start.
    selection: Literal["auto"] | None = None
    ai_review: bool | None = None
    confirmed: dict[Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9.-]{0,15}$")],
                    Annotated[str, Field(min_length=1, max_length=40)]] = Field(default_factory=dict, max_length=30)

    @model_validator(mode="after")
    def _auto_selection(self):
        if self.selection == AUTO:
            if self.strategy is not None or self.params is not None:
                raise ValueError("Auto-selected runs choose strategies per ticker; omit strategy and params.")
            if self.ai_review is None:
                self.ai_review = True
        else:
            if self.confirmed:
                raise ValueError("Confirmations apply to auto-selected runs only.")
            if self.horizon_mode == "auto":
                raise ValueError("Auto-horizon mode requires auto strategy selection.")
        return self

    @model_validator(mode="after")
    def _apply_params(self):
        if self.selection == AUTO:
            return self
        name = self.strategy or ("ai" if self.mode == "openai" else self.mode)
        raw = self.params
        if raw is None:
            return self
        self.params = signal_params.normalize(name, raw)
        windows = apply_params(name, raw)
        if windows:
            self.short, self.long = windows
        return self

    @model_validator(mode="after")
    def _resolve_exit_profile(self):
        if self.exit_profile is None:
            return self
        profile = exits.ExitProfile.from_dict(self.exit_profile)
        if self.horizon is None:
            self.horizon = profile.horizon
        elif profile.horizon != self.horizon:
            raise ValueError("The exit profile belongs to a different horizon.")
        self.exit_profile = profile.to_dict()
        return self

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


def paused(run):
    """True while a live run is paused (Prompt 79 E2): it stays enabled but claims, reviews and enters nothing."""
    return bool(run["paused_at"]) if "paused_at" in run.keys() else False


def run_floor(run):
    """The earliest candle end a live run may claim: its start, or its latest resume (no replay of paused candles)."""
    resumed = run["resumed_at"] if "resumed_at" in run.keys() else None
    return max(run["started_at"], resumed) if resumed else run["started_at"]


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
        if venues.exists(connection, "scanner_exit_targets"):
            for row in connection.execute(
                """SELECT j.id, j.run_id FROM automation_positions p
                   JOIN scanner_exit_targets t ON t.position=p.id
                   JOIN paper_automation_jobs j ON j.id=t.job
                   WHERE p.instrument='option' AND p.status='exiting' AND p.exit_ref IS NULL
                   AND j.status IN ('routing','filled','skipped')""",
            ).fetchall():
                _settle_route_claim(connection, row["run_id"], row["id"], "Deterministic scanner exit")
                connection.execute(
                    """UPDATE paper_automation_jobs SET status=CASE WHEN EXISTS(
                           SELECT 1 FROM tickets WHERE job=? AND side='SELL' AND status='filled'
                       ) THEN 'filled' ELSE 'skipped' END, reason='Recovered scanner route after restart.'
                       WHERE id=? AND status='routing'""", (row["id"], row["id"]),
                )
        _recover_preparing_tickets(connection)
        _recover_unlinked_exits(connection)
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


def start_automation(db_path, settings, *, replace_paused=None, standing_limits=None, require_empty=False):
    auto = settings.selection == AUTO
    if auto:
        # "openai" is the internal key of the AI-reviewed decision path (never shown); "auto" is deterministic.
        mode, chosen = ("openai" if settings.ai_review else AUTO), AUTO
    else:
        mode, chosen = _mode_for(settings)
        settings = settings.model_copy(update={"mode": mode})
    if settings.short >= settings.long:
        raise ValueError("The short SMA window must be smaller than the long window.")
    if settings.scanner and mode != "openai":
        raise ValueError("The AI scanner requires AI trade review.")
    if auto:
        strategy = AUTO_STRATEGY_ID
    elif is_combined(chosen):
        strategy = chosen.lower().replace(" ", "") + "-v1"
    else:
        strategy = STRATEGY_ID if settings.mode in ("sma", "openai") else settings.mode + "-crossover-v1"
    replay = settings.replay
    resolved_universe = None
    if settings.universe is not None:
        if replay:
            raise ValueError("Replay uses its recorded symbol.")
        resolved_universe = universe.resolve_universe(settings.universe)
        symbols = resolved_universe["symbols"]
        symbol = symbols[0]
    else:
        symbol = settings.symbol.upper()
        symbols = settings.symbols or [symbol]
    auto_horizon = auto and not replay and (
        settings.horizon_mode == "auto" or (settings.horizon is None and resolved_universe is not None)
    )
    effective_allow_overnight = (
        (True if settings.allow_overnight is None else bool(settings.allow_overnight))
        if auto_horizon else settings.allow_overnight
    )
    effective_expiry_cutoff = settings.option_expiry_cutoff or (
        "day_before" if (effective_allow_overnight or auto_horizon or settings.options) else None
    )
    if not auto_horizon and settings.horizon and settings.interval not in exits.HORIZON_INTERVALS[settings.horizon]:
        raise ValueError(f"A {settings.horizon} run uses {' or '.join(exits.HORIZON_INTERVALS[settings.horizon])} "
                         "candles.")
    if symbol != symbols[0] or len(set(symbols)) != len(symbols):
        raise ValueError("Choose distinct symbols with the primary symbol first.")
    if effective_allow_overnight is True and not replay and overnight_disabled_by_env():
        raise ValueError(OVERNIGHT_REFUSAL)
    if not auto_horizon and settings.horizon and not replay:
        check_cfg = {"exit_profile": settings.exit_profile or exits.default_profile(settings.horizon).to_dict()}
        if effective_allow_overnight is not None:
            check_cfg["allow_overnight"] = effective_allow_overnight
        if _overnight_refusal(check_cfg):
            raise ValueError(OVERNIGHT_REFUSAL)
    if auto and replay:
        raise ValueError("Replay runs use the SMA crossover rule from the replay panel; auto selection is live only.")
    selections = None
    if auto:
        # Per-ticker selection before the write lock: bounded indexed scorecard reads, no network. A ticker without a
        # passing strategy starts watch-only until the owner confirms its proposal (never a 409).
        from . import strategy_selection
        selections = strategy_selection.start_results(
            db_path, symbols,
            horizon="auto" if auto_horizon else settings.horizon,
            interval=settings.interval, confirmed=settings.confirmed,
            book=settings.book, use_preview=not replace_paused,
            horizon_mode="auto" if auto_horizon else "pinned",
            allow_overnight=bool(effective_allow_overnight) if auto_horizon else True,
        )
    elif settings.horizon:
        # Wave 7: a stored scorecard that fails the current strategy gate needs an explicit acknowledgement (409).
        from .recommend import require_acknowledgement
        require_acknowledgement(db_path, symbol, settings.horizon, chosen, settings.interval,
                                settings.gate_acknowledged)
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
        if settings.options and (replay or mode != "openai"):
            raise ValueError("Options automation requires a live run with AI trade review.")
        if settings.webull_paper and replay:
            raise ValueError("Webull paper automation requires a live run.")
        ensure_account(connection, book, symbol, replay.cursor if replay else None)
        active = connection.execute("SELECT * FROM paper_automation_runs WHERE book = ? AND enabled = 1", (book,)).fetchone()
        if replace_paused and (not active or active["id"] != replace_paused or not paused(active)):
            raise ValueError("The paused run changed. Review the current run before starting fresh.")
        if replace_paused:
            from .run_pause import _pending_webull
            if _pending_webull(connection, replace_paused):
                raise ValueError("Webull paper still has unresolved automated entries.")
        if active and require_empty:
            raise ValueError("Stop the current automation before starting a template.")
        if active:
            _stop(connection, active["id"], "A new automation run replaced this run.")
        run_id = str(uuid4())
        if settings.mixed:
            connection.execute("INSERT INTO mixed_runs VALUES (?)",(run_id,))
        if settings.options:
            connection.execute("INSERT INTO option_runs VALUES (?)",(run_id,))
        connection.executemany("INSERT INTO run_symbols VALUES (?,?,?)",
                               [(run_id, ticker, mode) for ticker in symbols])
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
        # The optional chart image compares a drawn SMA crossover, so it stays with the legacy SMA review path.
        chart_image = int(bool(settings.chart_image and mode == "openai" and not auto))
        profile = (settings.exit_profile or exits.default_profile(settings.horizon).to_dict()) if (
            not auto_horizon and settings.horizon
        ) else None
        connection.execute(
            """INSERT INTO automation_run_settings
               (run, strategy, ignore_news, supervisor, allow_0dte, risk_overrides, chart_image,
                horizon, exit_profile, gate_acknowledged, params_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (run_id, chosen, int(settings.news_mode == "off"), int(settings.supervisor and mode == "openai"),
             int(bool(overrides.get("allow_0dte"))), json.dumps(overrides), chart_image,
             None if auto_horizon else settings.horizon,
             json.dumps(profile) if profile else None,
             None if settings.gate_acknowledged is None else int(settings.gate_acknowledged),
             json.dumps(settings.params, separators=(",", ":")) if settings.params is not None else None),
        )
        stored = []
        if auto:
            from . import strategy_selection
            horizon = None if auto_horizon else strategy_selection.horizon_for(settings.horizon, settings.interval)
            connection.execute("UPDATE automation_run_settings SET selection = ?, ai_review = ?, horizon = ? "
                               "WHERE run = ?", (AUTO, int(bool(settings.ai_review)), horizon, run_id))
            stored = [strategy_selection.insert(connection, run_id, result, trigger="start") for result in selections]
        if not replay:
            from . import standing
            extra_limits = dict(standing_limits or {})
            if auto_horizon:
                extra_limits["horizon_mode"] = "auto"
                extra_limits["allow_overnight"] = bool(effective_allow_overnight)
                extra_limits["option_expiry_cutoff"] = effective_expiry_cutoff
            elif settings.horizon_mode is not None:
                extra_limits["horizon_mode"] = settings.horizon_mode
            if effective_allow_overnight is not None and not auto_horizon:
                extra_limits["allow_overnight"] = bool(effective_allow_overnight)
            if effective_expiry_cutoff is not None and not auto_horizon:
                extra_limits["option_expiry_cutoff"] = effective_expiry_cutoff
            if resolved_universe is not None:
                extra_limits["universe"] = resolved_universe
            if settings.small_portfolio_options_override:
                extra_limits["small_portfolio_options_override"] = True
            if extra_limits.get("risk_level"):
                risk_level(connection, book, extra_limits["risk_level"])
            standing.record_version(connection, run_id, standing.snapshot_settings(connection, run_id, extra_limits),
                                    datetime.fromisoformat(started))
    for state in stored:
        strategy_selection.remember(run_id, state["symbol"], state)
    return automation_state(db_path, run_id)


def stop_automation(db_path, run_id):
    with transaction(db_path) as connection:
        _run(connection, run_id)
        _stop(connection, run_id, "Paper automation stopped.")
    from . import strategy_selection
    strategy_selection.forget(run_id)
    return automation_state(db_path, run_id)


def _scope_clock(connection, run, request):
    member = connection.execute("SELECT mode FROM run_symbols WHERE run=? AND ticker=?",
                                (run["id"], request.symbol.upper())).fetchone()
    cfg = _settings(connection, run["id"]) if member else None
    auto_horizon = bool(cfg and cfg.get("horizon_mode") == "auto")
    interval_ok = (request.interval in INTERVAL_MINUTES) if auto_horizon else (request.interval == run["interval"])
    if not member or not interval_ok or (request.short, request.long) != (run["short_window"], run["long_window"]):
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
    from .run_pause import recovery_blocks_entries

    if recovery_blocks_entries(db_path, run_id):
        return {"status": "paused"}
    if request.chart_session:
        raise ValueError("Retrospective chart analysis cannot drive automation.")
    start = request.timestamp.astimezone(UTC)
    cutoff = stamp(_candle_end(start, request.interval))
    candle = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    candle_interval = request.interval
    with transaction(db_path) as connection:
        run = _run(connection, run_id)
        if not run["enabled"]:
            return {"status": "stopped"}
        if paused(run):
            return {"status": "paused"}
        clock = _scope_clock(connection, run, request)
        existing = connection.execute(
            """SELECT 1 FROM paper_automation_jobs WHERE book = ? AND strategy = ? AND symbol = ?
               AND interval = ? AND candle = ?""",
            (run["book"], run["strategy"], request.symbol.upper(), candle_interval, candle),
        ).fetchone()
        if existing:
            return {"status": "already_handled"}
        if cutoff > clock or cutoff <= run_floor(run):
            return {"status": "outside_run"}
        added = connection.execute(
            """SELECT change.value->>'at' FROM scanner_membership m, json_each(m.changes_json) AS change
               WHERE m.run=? AND change.value->>'symbol'=? AND change.value->>'action'='added'
               ORDER BY change.key LIMIT 1""", (run_id, request.symbol.upper()),
        ).fetchone()
        if added and datetime.fromisoformat(cutoff) <= datetime.fromisoformat(added[0]):
            return {"status": "outside_run"}
        job_id = str(uuid4())
        from . import standing
        version = standing.settings(connection, run_id)[0] if run["replay_start"] is None else None
        if version is not None and standing.armed(connection):
            day = standing._day(datetime.fromisoformat(cutoff))
            prepared = connection.execute("SELECT opened,closed,prepared_at FROM standing_run_days WHERE run=? AND session=?",
                                          (run_id, day)).fetchone()
            if (not prepared or not prepared["opened"] < cutoff <= prepared["closed"]
                    or cutoff <= prepared["prepared_at"]):
                return {"status": "outside_run"}
        connection.execute(
            """INSERT INTO paper_automation_jobs
               (id, run_id, book, symbol, interval, strategy, candle, cutoff, cursor, status, settings_version)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'preparing', ?)""",
            (job_id, run_id, run["book"], request.symbol.upper(), candle_interval, run["strategy"], candle, cutoff,
             request.replay.cursor if request.replay else None, version),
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
        auto = bool(cfg) and cfg.get("selection") == AUTO
        held = _auto_positions(connection, run_id, request.symbol.upper()) if cfg and not request.replay else []
        prior_record = _previous_record(connection, run_id, request.symbol.upper()) if cfg else None
        level = risk_level(connection, run["book"]) if cfg else None
        prior_signal = _previous_signal(connection, run_id, request.symbol.upper()) if cfg else None
        local_basis = portfolio_equity(connection, run["book"]) if cfg and not request.replay and not remote else None
    try:
        account=option_strategy.account(db_path,run["book"],request.symbol.upper(),remote) if remote or options or (has_contracts and not request.replay) else None
        basis = (_remote_basis(account) if remote else local_basis) if cfg and not request.replay else None
        # Runs with settings build option_plan in _enrich so allow_0dte and risk overrides reach the candidate.
        snapshot = create_snapshot(db_path, request, source, risk=risk,
                                   strategy="sma" if mode in ("openai", AUTO) else mode,
                                   automation_account=account,options=options and not cfg,mixed=mixed,previous=previous,
                                   news_mode=cfg["news_mode"] if cfg else None,
                                   supervisor=cfg["supervisor"] if cfg else None,
                                   live_claim=not request.replay)
        decision = None
        sym_cfg = cfg
        if auto:
            from . import strategy_selection
            selection = strategy_selection.current(db_path, run_id, request.symbol.upper())
            sym_cfg = _symbol_cfg(cfg, selection=selection, interval=request.interval)
            record, crossover, decision = _enrich_auto(db_path, snapshot, sym_cfg, selection=selection, held=held,
                                                       previous=prior_record, options=options, level=level,
                                                       basis=basis, live=not request.replay)
        else:
            record, crossover = _enrich(db_path, snapshot, cfg, mode=mode, options=options, level=level,
                                        previous=prior_signal, basis=basis, live=not request.replay,
                                        reseed=bool((prior_record or {}).get("reseed")), held=held,
                                        mixed=mixed) if cfg else (None, None)
    except Exception:
        with transaction(db_path) as connection:
            connection.execute(
                """UPDATE paper_automation_jobs SET status = 'skipped', reason = ?
                   WHERE id = ? AND status = 'preparing'""",
                ("The frozen chart snapshot could not be created.", job_id),
            )
        return {"id": job_id, "status": "skipped"}
    routed = []
    managed_exit = None
    scanner_route = None
    with transaction(db_path) as connection:
        row = connection.execute(
            """UPDATE paper_automation_jobs SET snapshot_id = ?, status = 'awaiting_capture'
               WHERE id = ? AND status = 'preparing' RETURNING id""", (snapshot["id"], job_id),
        ).fetchone()
        if row and record:
            _store_signal(connection, run_id, request.symbol.upper(), record)
        allowed = snapshot["facts"].get("allowed_order")
        if row and allowed and allowed["action"] == "sell" and _uses_scanner(connection, run_id) and (
            not allowed["position_id"] or connection.execute(
                """SELECT 1 FROM automation_positions WHERE id=? AND venue='local' AND exit_state IS NULL""",
                (allowed["position_id"],),
            ).fetchone()
        ):
            facts = snapshot["facts"]
            plan = dict(code=allowed["code"], quantity=allowed["max_quantity"])
            if allowed["instrument"] == "option":
                facts = dict(facts, option_plan=plan)
            job = _job(connection, run_id, job_id)
            if datetime.now(UTC) - datetime.fromisoformat(job["cutoff"]) > MAX_DECISION_AGE:
                _skip(connection, job_id, "Expired scanner exit signal.")
            else:
                scanner_route = _submit_scanner_exit(connection, run, job, facts, allowed["instrument"], plan,
                                                     "Deterministic scanner exit", exact=allowed["position_id"])
            result = dict(_job(connection, run_id, job_id))
        elif row and allowed and allowed["position_id"]:
            managed_exit = allowed["position_id"]
            reason = decision["reason"] if decision else "Deterministic reversal of the entry strategy."
            if allowed["instrument"] == "option":
                connection.execute("""UPDATE automation_positions SET exit_reason='signal_reversal'
                    WHERE id=? AND status='open' AND run=?""", (managed_exit, run_id))
                managed_exit = None
            _skip(connection, job_id, reason, "signal_exit")
            result = dict(_job(connection, run_id, job_id))
        elif row and "allowed_order" in snapshot["facts"] and not allowed:
            reason = decision["reason"] if decision else "No eligible deterministic order."
            _skip(connection, job_id, reason, "no_order")
            result = dict(_job(connection, run_id, job_id))
        elif row and allowed and allowed["action"] == "sell":
            result = _apply_indicator(connection, run_id, job_id, snapshot, "Primary strategy", cfg=sym_cfg,
                                      level=level, crossover="down", combined=True, routed=routed)
        elif row and auto and not crossover:
            # No actionable Python edge from any evaluated strategy: no order and no model call. (A review could
            # never order here: decisions._validate needs a matching up/down signal for buy, sell and close.)
            _skip(connection, job_id, decision["reason"], "no_order")
            result = dict(_job(connection, run_id, job_id))
        elif row and auto and mode == AUTO:
            result = _apply_indicator(connection, run_id, job_id, snapshot, decision["label"], cfg=sym_cfg, level=level,
                                      crossover=crossover, combined=True, routed=routed)
        elif row and mode != "openai":
            registry = bool(cfg) and (is_combined(cfg["strategy"]) or cfg.get("params") is not None)
            result = _apply_indicator(connection, run_id, job_id, snapshot,
                                      cfg["strategy"] if registry else mode.upper(), cfg=cfg, level=level,
                                      crossover=crossover if registry else None, combined=registry, routed=routed)
        else:
            result = {"id": job_id, "status": "awaiting_capture", "snapshot": snapshot} if row else {"status": "stopped"}
    if scanner_route:
        _route_saved_order(db_path, run_id, job_id, scanner_route, "Deterministic scanner exit")
        with _reader(db_path) as connection:
            return dict(_job(connection, run_id, job_id))
    if managed_exit:
        with _reader(db_path) as connection:
            position_row = connection.execute("SELECT * FROM automation_positions WHERE id=?",
                                              (managed_exit,)).fetchone()
        if position_row:
            target = dict(position_row)
            reversal = risk_rules.ExitDecision("exit", "signal_reversal", None, target["high_water"], None)
            status = _route_exit(db_path, target, reversal, {}, venues.submit, datetime.now(UTC),
                                 quantity=allowed["max_quantity"], job_id=job_id)
            with transaction(db_path) as connection:
                job = _job(connection, run_id, job_id)
                if job["status"] == "signal_exit":
                    if status is None:
                        _skip(connection, job_id, "Position changed before the reversal could claim its exit.")
                    elif status != "submitted":
                        _skip(connection, job_id, result["reason"], "skipped" if status == "failed" else status)
                result = dict(_job(connection, run_id, job_id))
    if routed:
        facts, action, quantity, claim_why, gates = routed[0]
        try:
            option_strategy.route(db_path, job_id, facts, action, quantity)
        finally:
            if claim_why:
                _finish_webull_exit_claim(db_path, run_id, job_id, claim_why)
        _record_routed_entry(db_path, run_id, job_id, gates=gates)
        with _reader(db_path) as connection:
            return dict(_job(connection, run_id, job_id))
    return result


def _apply_indicator(connection, run_id, job_id, snapshot, label, *, cfg=None, level=None, crossover=None,
                     combined=False, routed=None):
    run = _run(connection, run_id)
    job = _job(connection, run_id, job_id)
    facts = snapshot["facts"]
    signal = crossover if combined else facts.get("signal", facts["sma"])["crossover"]
    if not run["enabled"] or paused(run) or snapshot["missing"] or (
            facts["market_data"] == "constructed" and not run["test_mode"]):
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
        allowed = facts.get("allowed_order")
        entry = None
        live = bool(cfg) and run["replay_start"] is None
        if side == "buy" and cfg is None and run["replay_start"] is None:
            from . import standing
            refusal = standing.entry_refusal(connection, job["book"], datetime.now(UTC), job=job)
            if refusal:
                _skip(connection, job_id, refusal, "no_order")
                return dict(_job(connection, run_id, job_id))
        if live and side == "sell":
            if allowed and _book_entry_position(connection, job["book"], job["symbol"]):
                _skip(connection, job_id, "An exit engine owns exposure on this ticker.", "no_order")
                return dict(_job(connection, run_id, job_id))
            refusal = _sell_refusal(connection, run_id, job["symbol"])
            if refusal:
                _skip(connection, job_id, refusal, "no_order")
                return dict(_job(connection, run_id, job_id))
            qty = _exit_quantity(connection, run_id, job["symbol"], facts["account"]["shares"])
            if qty <= 0:
                _skip(connection, job_id, "No whole shares available to sell.", "no_order")
                return dict(_job(connection, run_id, job_id))
        if live and side == "buy":
            refusal = _entry_time_refusal(cfg, datetime.now(UTC))
            if refusal:
                _skip(connection, job_id, refusal, "no_order")
                return dict(_job(connection, run_id, job_id))
            refusal = _entry_refusal(connection, job["book"], job["symbol"], job=job) or _selection_entry_refusal(
                connection, job, facts)
            if refusal:
                _skip(connection, job_id, refusal, "no_order")
                return dict(_job(connection, run_id, job_id))
            qty, entry = _live_stock_entry(connection, job["symbol"], snapshot, cfg, level)
            if not qty:
                _skip(connection, job_id, entry, "no_order")
                return dict(_job(connection, run_id, job_id))
        if allowed:
            qty = min(qty, allowed["max_quantity"])
        if live and venues.linked(connection, job["book"]):
            connection.execute("UPDATE paper_automation_jobs SET status='routing', reason=? WHERE id=?",
                               (f"{label} {'signalled' if combined else 'crossed'} {signal}; routing to Webull paper.",
                                job_id))
            claim_why = None
            if side == "sell":
                claim_why = f"Deterministic {label} {signal} signal"
                _claim_webull_exit(connection, run_id, job["symbol"], job_id, claim_why)
            if routed is not None:
                routed.append((facts, side, qty, claim_why, entry.get("gates") if entry else None))
            return dict(_job(connection, run_id, job_id))
        order = submit_order(connection, job["book"], job["symbol"], side, job_id, qty, job["cursor"])
        connection.execute("UPDATE paper_automation_jobs SET order_id=?,status=?,reason=? WHERE id=?",
                           (order["id"], "pending" if order["status"] == "pending" else "skipped",
                            order["reason"] or f"{label} {'signalled' if combined else 'crossed'} {signal}.", job_id))
        if live and side == "sell" and order["status"] == "pending":
            _claim_for_exit(connection, run_id, job["symbol"], order["id"], f"{label} {signal} signal")
        if entry and order["status"] == "pending":
            _insert_position(connection, run, job, code=job["symbol"], instrument="stock", venue="local",
                             quantity=qty, entry_price=facts["close"], plan=entry["plan"], sizing=entry["sizing"],
                             gates=entry["gates"], order_id=order["id"], exit_state=entry.get("exit_state"))
    return dict(_job(connection, run_id, job_id))


def _skip(connection, job_id, reason, status="skipped"):
    connection.execute("UPDATE paper_automation_jobs SET status = ?, reason = ? WHERE id = ?",
                       (status, reason, job_id))


def apply_saved_decision(db_path, run_id, job_id, decision_id):
    routed=_apply_saved(db_path,run_id,job_id,decision_id)
    if routed:
        why = "Deterministic scanner exit" if decision_id is None else "Reviewed sell decision"
        _route_saved_order(db_path, run_id, job_id, routed, why)


def _route_saved_order(db_path, run_id, job_id, routed, why):
    facts, action, quantity, gates = routed
    try:
        plan = facts.get("option_plan")
        if why == "Deterministic scanner exit" and plan and "limit" not in plan:
            price = _exit_price(db_path, dict(plan, instrument="option"), {}, "signal_reversal")
            if not price:
                raise ValueError("No executable scanner exit bid.")
            facts = dict(facts, option_plan=dict(plan, limit=str(price)))
        option_strategy.route(db_path, job_id, facts, action, quantity)
    except Exception as error:
        if why != "Deterministic scanner exit":
            raise
        with transaction(db_path) as connection:
            connection.execute("""UPDATE paper_automation_jobs SET status='skipped', reason=?
                                  WHERE id=? AND status='routing'""",
                               (str(error) if isinstance(error, ValueError) else "Paper exit routing failed.", job_id))
    finally:
        _finish_webull_exit_claim(db_path, run_id, job_id, why)
    _record_routed_entry(db_path, run_id, job_id, gates=gates)


def _apply_saved(db_path,run_id,job_id,decision_id):
    with transaction(db_path) as connection:
        run = _run(connection, run_id)
        job = _job(connection, run_id, job_id)
        if job["decision_id"]:
            return
        decision = None
        why = "Deterministic scanner exit"
        if decision_id is not None:
            row = connection.execute("SELECT decision_json FROM decisions WHERE id = ?", (decision_id,)).fetchone()
            decision = json.loads(row[0]) if row else None
            if not decision or decision["snapshot_id"] != job["snapshot_id"]:
                raise ValueError("The saved decision belongs to a different candle.")
            connection.execute("UPDATE paper_automation_jobs SET decision_id = ? WHERE id = ?", (decision_id, job_id))
        if not run["enabled"] or paused(run) or job["status"] != "analyzing":
            return
        frozen = _snapshot(connection, job["snapshot_id"])
        if decision is None:
            facts = (frozen or {}).get("facts") or {}
            reductions = reducing_actions(facts) if _uses_scanner(connection, run_id) else set()
            if not frozen or frozen["missing"] or not reductions:
                _skip(connection, job_id, "No checked exposure reduction.")
                return
            action = "sell"
            plan = facts.get("option_plan") or {}
            instrument = "option" if "option" in reductions or "option_plan" in facts and not facts.get("mixed") else "stock"
            if instrument == "stock":
                facts = {key: value for key, value in facts.items() if key != "option_plan"}
            quantity = 0  # The transaction resolves the position and quantity after validating the frozen evidence.
        else:
            facts = decision["facts"]
            if decision["status"] != "valid" or decision["reviewer"]["answers"].get("verdict") != "accept":
                _skip(connection, job_id, decision["explanation"])
                return
            if decision["capture"] and (decision["visual_comparison"] or {}).get("status") != "matches":
                _skip(connection, job_id, "Automation requires matching chart evidence.")
                return
            action, quantity = decision["proposal"], decision.get("quantity")
            why = "Reviewed sell decision"
        account = facts.get("account") if facts else None
        if not account or (account["book"], facts["symbol"], facts["interval"], facts["candle_timestamp"]) != (
            job["book"], job["symbol"], job["interval"], job["candle"],
        ):
            _skip(connection, job_id, "The decision does not match this paper account and candle.")
            return
        if facts["market_data"] == "constructed" and not run["test_mode"]:
            _skip(connection, job_id, "Constructed decisions require a disposable replay account.")
            return
        if action in ("hold", "wait"):
            _skip(connection, job_id, f"{action.capitalize()} creates no order.", "no_order")
            return
        allowed = (frozen or {}).get("facts", {}).get("allowed_order")
        if decision is not None and frozen and "allowed_order" in frozen["facts"]:
            frozen_facts = frozen["facts"]
            if not allowed or allowed["action"] != "buy" or action != "buy" or \
                    type(decision["quantity"]) is not int or not 0 < decision["quantity"] <= allowed["max_quantity"]:
                _skip(connection, job_id, "The review did not approve the exact frozen entry.")
                return
            facts = dict(frozen_facts)
            if allowed["instrument"] == "stock":
                facts.pop("option_plan", None)
        test_allowed = bool(run["test_mode"] and facts["market_data"] == "constructed")
        if (decision and not decision["eligible_for_paper_order"] and not test_allowed
                or decision is None and facts["market_data"] != "recorded" and not test_allowed):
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
        if decision is None:
            if frozen and "allowed_order" in frozen["facts"] and (
                not allowed or allowed["action"] != "sell" or allowed["instrument"] != instrument
                or allowed["code"] != (plan["code"] if instrument == "option" else job["symbol"])
                or not allowed["position_id"]
            ):
                _skip(connection, job_id, "No exact frozen scanner exit authorization.")
                return
            return _submit_scanner_exit(connection, run, job, facts, instrument, plan, why,
                                        exact=allowed["position_id"] if allowed else None)
        cfg = _entry_cfg(_settings(connection, run_id), facts, connection=connection, run_id=run_id,
                         symbol=job["symbol"], interval=job["interval"])
        live = bool(cfg) and run["replay_start"] is None
        if action == "buy" and cfg is None and run["replay_start"] is None:
            from . import standing
            refusal = standing.entry_refusal(connection, job["book"], datetime.now(UTC), job=job)
            if refusal:
                _skip(connection, job_id, refusal, "no_order")
                return
        if live and action == "buy" and (refusal := _entry_refusal(connection, job["book"], job["symbol"], job=job)
                                         or _selection_entry_refusal(connection, job, facts)):
            _skip(connection, job_id, refusal, "no_order")
            return
        # Refusals that must happen before ANY order, including Webull-routed and option entries.
        refusal = ((_overnight_refusal(cfg) or _entry_time_refusal(cfg, datetime.now(UTC))) if action == "buy"
                   else _sell_refusal(connection, run_id, job["symbol"])) if live else None
        if refusal:
            _skip(connection, job_id, refusal, "no_order")
            return
        if "option_plan" in facts or venues.linked(connection,job["book"]):
            entry_gates = None
            if live and action == "buy" and "option_plan" not in facts:
                # A Webull-routed STOCK entry passes the same Level 1 gate before any network submission.
                entry_gates, refusal = _stock_quote_gate(connection, job["symbol"], datetime.now(UTC),
                                                         interval=job["interval"])
                if refusal:
                    _skip(connection, job_id, refusal, "no_order")
                    return
            connection.execute("UPDATE paper_automation_jobs SET status='routing' WHERE id=?",(job_id,))
            if action == "sell" and venues.linked(connection, job["book"]):
                _claim_webull_exit(connection, run_id, job["symbol"], job_id, why)
            return facts,action,quantity,entry_gates
        entry = None
        if live and action == "sell" and _open_fixed_plan(connection, run_id, job["symbol"]):
            quantity = _exit_quantity(connection, run_id, job["symbol"], quantity)
        if cfg and action == "buy" and run["replay_start"] is None:
            quantity, entry = _live_stock_entry(connection, job["symbol"], _snapshot(connection, job["snapshot_id"]),
                                                cfg, risk_level(connection, job["book"]))
            if not quantity:
                _skip(connection, job_id, entry, "no_order")
                return
            if allowed:
                quantity = min(quantity, decision["quantity"])
        order = submit_order(connection, job["book"], job["symbol"], action, decision_id,
                             quantity, job["cursor"])
        connection.execute("UPDATE paper_automation_jobs SET order_id = ?, status = ?, reason = ? WHERE id = ?",
                           (order["id"], "pending" if order["status"] == "pending" else "skipped",
                            order["reason"], job_id))
        if live and action == "sell" and order["status"] == "pending":
            _claim_for_exit(connection, run_id, job["symbol"], order["id"], why)
        if entry and order["status"] == "pending":
            _insert_position(connection, run, job, code=job["symbol"], instrument="stock", venue="local",
                             quantity=quantity, entry_price=facts["close"], plan=entry["plan"],
                             sizing=entry["sizing"], gates=entry["gates"], order_id=order["id"],
                             exit_state=entry.get("exit_state"))


def _submit_scanner_exit(connection, run, job, facts, instrument, plan, why, *, exact=None):
    code = plan["code"] if instrument == "option" else job["symbol"]
    target = scanner_exit.owned(connection, job, instrument, code) if run["replay_start"] is None else None
    if target is None or (exact is not None and exact != target["id"]):
        _skip(connection, job["id"], "Scanner exit needs a verified position owned exclusively by this run.", "no_order")
        return None
    quantity = target["quantity"]
    allowed = facts.get("allowed_order")
    if ((allowed and allowed["max_quantity"] != quantity)
            or (instrument == "option" and plan["quantity"] != quantity)):
        _skip(connection, job["id"], "The frozen exit quantity no longer matches this run's position.", "no_order")
        return None
    if instrument == "option":
        connection.execute("INSERT INTO scanner_exit_targets VALUES (?,?)", (job["id"], target["id"]))
        connection.execute("UPDATE paper_automation_jobs SET status='routing' WHERE id=?", (job["id"],))
        _update(connection, target["id"], "open", status="exiting", exit_reason="signal_reversal",
                exit_at=stamp(datetime.now(UTC)), exit_attempts=target["exit_attempts"] + 1,
                note=_webull_claim_note(why, job["id"]))
        _clear_exit_dispatch(connection, target["id"])
        return facts, "sell", quantity, None

    order = submit_order(connection, job["book"], code, "sell", job["id"], quantity, job["cursor"])
    pending = order["status"] == "pending"
    connection.execute("UPDATE paper_automation_jobs SET order_id=?, status=?, reason=? WHERE id=?",
                       (order["id"], "pending" if pending else "skipped", order["reason"] or why, job["id"]))
    if pending:
        connection.execute("INSERT INTO scanner_exit_targets VALUES (?,?)", (job["id"], target["id"]))
        _update(connection, target["id"], "open", status="exiting", exit_order=order["id"],
                exit_reason="signal_reversal", exit_at=stamp(datetime.now(UTC)),
                exit_attempts=target["exit_attempts"] + 1, note=why)
        _clear_exit_dispatch(connection, target["id"])
    return None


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


async def _prewarm_news_async(snapshot, db_path, run_id, job_id):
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
    async def judge(*args, **kwargs):
        await asyncio.to_thread(_require_active_analysis, db_path, run_id, job_id)
        return await news.judge_relevance_async(*args, **kwargs)

    await news.decision_news_async(facts.get("symbol"), news_mode="auto", context=context, judge=judge)


def _begin_analysis(db_path, run_id, job_id, request):
    with transaction(db_path) as connection:
        run = _run(connection, run_id)
        job = _job(connection, run_id, job_id)
        if not run["enabled"] or paused(run) or job["status"] != "awaiting_capture":
            return dict(job), None
        scan = _uses_scanner(connection, run_id)
        frozen = _snapshot(connection, job["snapshot_id"]) if scan else None
        reduce = bool(frozen and not frozen["missing"] and reducing_actions(frozen["facts"]))
        if not request.image_url and request.capture_error and not reduce:
            _skip(connection, job_id, request.capture_error)
            return dict(_job(connection, run_id, job_id)), None
        connection.execute("UPDATE paper_automation_jobs SET status = 'analyzing' WHERE id = ?", (job_id,))
        cfg = _settings(connection, run_id)
        mode = _job_mode(connection, run, job["symbol"])
        want_chart = (
            request.image_url is None and not request.capture_error
            and mode == "openai" and bool(cfg and cfg.get("chart_image"))
        )
        return dict(job), {"scan": scan, "reduce": reduce, "want_chart": want_chart, "mode": mode}


def _record_scan_result(db_path, run_id, job_id, selected, evidence):
    with transaction(db_path) as connection:
        current = _job(connection, run_id, job_id)
        owner = _run(connection, run_id)
        stopped = not owner["enabled"] or paused(owner) or current["status"] != "analyzing"
        connection.execute("INSERT INTO scanner_log VALUES (?, ?)",
                           (job_id, ("Late result after stop. " if stopped else "") + evidence))
        if stopped:
            return dict(current)
        if not selected:
            _skip(connection, job_id, evidence)
            return dict(_job(connection, run_id, job_id))
    return None


def _require_active_analysis(db_path, run_id, job_id):
    from .decisions import ProviderFailure
    with _reader(db_path) as connection:
        active = _job(connection, run_id, job_id)["status"] == "analyzing"
    if not active:
        raise ProviderFailure("automation_paused", "Automation is no longer reviewing this candle.")


def _call_decide(decide, db_path, run_id, job_id, snapshot_id, image_url):
    if decide is request_decision:
        from . import news
        return decide(db_path, snapshot_id, image_url=image_url, news_judge=news.judge_relevance,
                      before_model_call=lambda: _require_active_analysis(db_path, run_id, job_id))
    return decide(db_path, snapshot_id, image_url=image_url)


def _fail_analysis(db_path, run_id, job_id, exc):
    import traceback
    frame = traceback.extract_tb(exc.__traceback__)[-1]
    detail = f"Analysis interrupted ({type(exc).__name__} in {frame.name}, line {frame.lineno}). Check order history."
    with transaction(db_path) as connection:
        if _job(connection, run_id, job_id)["status"] == "analyzing":
            _skip(connection, job_id, detail)
    return detail


def _apply_scanner_exit(db_path, run_id, job_id):
    result = _record_scan_result(db_path, run_id, job_id, True, "Deterministic exposure reduction.")
    if result is not None:
        return result
    apply_saved_decision(db_path, run_id, job_id, None)
    with _reader(db_path) as connection:
        return dict(_job(connection, run_id, job_id))


def analyze_candle(db_path, run_id, job_id, request, decide):
    job, state = _begin_analysis(db_path, run_id, job_id, request)
    if state is None:
        return job
    try:
        if state["reduce"]:
            return _apply_scanner_exit(db_path, run_id, job_id)
        snapshot = None
        if state["scan"]:
            snapshot = get_snapshot(db_path, job["snapshot_id"])
            try:
                selected, evidence = asyncio.run(screen(
                    snapshot, before_model_call=lambda: _require_active_analysis(db_path, run_id, job_id)))
            except Exception:
                selected = False
                evidence = "Scanner unavailable or invalid reply."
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
        with _reader(db_path) as connection:
            latest = dict(_job(connection, run_id, job_id))
        if latest["status"] != "analyzing":
            return latest
        decision = _call_decide(decide, db_path, run_id, job_id, job["snapshot_id"], image_url)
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
        if state["reduce"]:
            return await asyncio.to_thread(_apply_scanner_exit, db_path, run_id, job_id)
        snapshot = None
        if state["scan"]:
            snapshot = await asyncio.to_thread(get_snapshot, db_path, job["snapshot_id"])
            try:
                selected, evidence = await screen(
                    snapshot, before_model_call=lambda: _require_active_analysis(db_path, run_id, job_id))
            except Exception:
                selected = False
                evidence = "Scanner unavailable or invalid reply."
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
            await _prewarm_news_async(snapshot, db_path, run_id, job_id)
        def active_job():
            with _reader(db_path) as connection:
                return dict(_job(connection, run_id, job_id))

        latest = await asyncio.to_thread(active_job)
        if latest["status"] != "analyzing":
            return latest
        decision = await asyncio.to_thread(_call_decide, decide, db_path, run_id, job_id, job["snapshot_id"], image_url)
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
                decided = decision["facts"] or {}
                authorizing = decided.get("authorizing")
                if isinstance(authorizing, dict):
                    job["signal_label"] = authorizing.get("label")
                job.update(proposal=decision["proposal"], verdict=decision["reviewer"]["answers"].get("verdict"),
                           crossover=authorizing.get("direction") if isinstance(authorizing, dict)
                           else decided.get("sma", {}).get("crossover"),
                           analysis_status=decision["status"], explanation=decision["explanation"],
                           capture=decision["capture"], provider=decision["provider"], decision_calls=decision_calls)
            if not job["decision_id"] and job["snapshot_id"]:
                saved = connection.execute("SELECT snapshot_json FROM decision_snapshots WHERE id=?",
                                           (job["snapshot_id"],)).fetchone()
                if saved:
                    facts = json.loads(saved[0])["facts"]
                    authorizing = facts.get("authorizing")
                    if isinstance(authorizing, dict):
                        job["crossover"] = authorizing.get("direction")
                        job["signal_label"] = authorizing.get("label")
                        job["explanation"] = authorizing.get("reason")
                    else:
                        signal = facts.get("signal", facts["sma"])
                        job["crossover"] = signal["crossover"]
                        if "explanation" in signal:
                            job["explanation"] = signal["explanation"]
            jobs.append(job)
        extra = _wave2_state(connection, run, latest_news)
        from . import run_pause
        from .standing import lifecycle_state, loss_event
        pause = run_pause.pause_state(connection, run)
        history = run_pause.events(connection, run_id)
        lifecycle = lifecycle_state(run)
        loss = loss_event(connection, run["book"]) if run["replay_start"] is None else None
        if loss:
            history = [loss, *history]
    return {"run": dict(run, scanner=scanner, paused=pause is not None, pause=pause, **extra["run"], **lifecycle),
            "account": {"cash": account["cash"], "shares": account["shares"]}, "jobs": jobs, "events": history,
            **extra["state"]}


# ---------------------------------------------------------------------------
# Wave 2: run settings, risk overrides, deterministic strategy signals and the
# Tier 1 exit engine. Everything below is pure Python with no LLM calls. Exits
# run from a backend task (main.py lifespan), never from the browser.
# ---------------------------------------------------------------------------

from dataclasses import fields as _dc_fields, replace as _dc_replace
from decimal import Decimal
from itertools import groupby as _groupby
import math
import time as _time

from . import indicators, risk as risk_rules
from .observations import SOURCE as OBSERVATION_SOURCE
from .paper import _last_trade, holdings as paper_holdings
from .timeframes import INTERVAL_MINUTES, trading_bounds

MODE_STRATEGIES = {
    "sma": ("SMA crossover", "Buys an upward and sells a downward crossover of two completed-candle SMAs."),
    "ema": ("EMA crossover", "Buys and sells when the short EMA crosses the long EMA on completed candles."),
    "rsi": ("RSI (14)", "Buys a cross back above 30 and sells a cross below 70 on completed candles."),
    "macd": ("MACD histogram", "Buys and sells on MACD (12, 26, 9) histogram zero crossings."),
    "ai": ("AI-reviewed SMA crossover", "Earlier runs: an AI analyst and reviewer checked the SMA crossover and the "
                                        "account before each order."),
}
_COMPONENT_LABELS = {"rsi": "RSI", "ema_cross": "EMA cross", "vwap": "VWAP", "macd": "MACD", "orb": "Opening range",
                     "adx": "ADX", "sma_cross": "SMA cross", "rsi_reversion": "RSI reversion"}
_SIGNAL_STRATEGY_DESCRIPTIONS = {
    "rsi_reversion": (
        "RSI mean reversion (2-period + 200-SMA)",
        "Buys deep 2-period RSI pullbacks (<10) above the 200-bar SMA trend filter and sells rebounds (>90).",
    ),
    "adx": (
        "ADX directional trend",
        "Trades +DI / -DI directional crossovers only when Wilder ADX confirms an active trend (≥22).",
    ),
    "orb": (
        "Opening range breakout (ORB)",
        "Buys breakouts above and sells breakdowns below the session's first 15-bar opening range.",
    ),
    "vwap": (
        "Session VWAP crossover",
        "Buys reclaims above and sells losses below the intraday volume-weighted average price.",
    ),
}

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


def _signal_strategies():
    """Single registry signals that run as their own strategy (vwap, orb, adx). Signals that are also built-in
    modes (rsi, macd) or aliases of them (ema_cross -> ema, sma_cross -> sma) keep the mode."""
    from .recommend import live_strategy_name
    return [name for name in indicators.list_signals() if live_strategy_name(name) not in MODE_STRATEGIES]


def runnable_strategies():
    """Every strategy name a live automation run accepts (modes, sweep aliases, single signals, combined)."""
    from .recommend import LIVE_STRATEGY_NAMES
    return [*MODE_STRATEGIES, *sorted(LIVE_STRATEGY_NAMES), *_signal_strategies(), *_combined_names()]


def resolve_strategy(name):
    """Canonical strategy name: a mode key (sma, ema, rsi, macd, ai), a single registry signal (vwap, orb, adx)
    or a registered combined strategy. Sweep family names ema_cross / sma_cross resolve to the ema / sma modes
    (recommend.live_strategy_name, the inverse of the gate lookup's recommend.strategy_key)."""
    from .recommend import live_strategy_name
    key = str(name).strip()
    low = live_strategy_name(key.lower())
    if low in ("ai", "openai"):
        return "ai"
    if low in MODE_STRATEGIES or low in _signal_strategies():
        return low
    compact = key.upper().replace(" ", "")
    for registered in _combined_names():
        if registered.replace(" ", "").upper() == compact:
            return registered
    raise ValueError(f"Unknown strategy: {key[:40]}. Live automation runs: {', '.join(runnable_strategies())}.")


def is_combined(name):
    """True for strategies evaluated through indicators.evaluate_strategy (combined and single signals)."""
    return bool(name) and name not in MODE_STRATEGIES


def strategy_spec(name):
    """Argument for indicators.evaluate_strategy: a single signal becomes a one-component all-agree spec (the
    same spec backtest.resolve_strategy builds), a registered combined strategy stays a name."""
    if name in _signal_strategies():
        return {"name": name, "components": [name], "agreement": "all_agree", "threshold": 1.0}
    return name


def apply_params(name, params):
    """Keep the legacy return contract for moving-average callers while validating every live family.

    All families are normalized by :mod:`signal_params`; EMA/SMA additionally return their short/long tuple so
    existing run columns and request scope checks retain their established behaviour.
    """
    if not params:
        return None
    values = signal_params.normalize(name, params)
    family = signal_params.family_name(name)
    return (values["short"], values["long"]) if family in ("ema_cross", "sma_cross") else None


def strategy_options():
    """Payload for GET /api/automation/options."""
    from . import news
    strategies = [{"name": key, "label": label, "description": text, "kind": "ai" if key == "ai" else "indicator"}
                  for key, (label, text) in MODE_STRATEGIES.items()]
    for name in _signal_strategies():
        label, text = _SIGNAL_STRATEGY_DESCRIPTIONS.get(
            name, (_COMPONENT_LABELS.get(name, name), f"Evaluates the {_COMPONENT_LABELS.get(name, name)} signal.")
        )
        strategies.append({"name": name, "label": label, "description": text, "kind": "signal"})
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
            "risk_pct_by_level": dict(risk_rules.RISK_PCT),
            "risk_profiles": {k: v.to_dict() for k, v in risk_rules.RISK_PROFILES.items()},
            "horizon_mode_default": "auto",
            "allow_overnight_default": not overnight_disabled_by_env(),
            "option_expiry_cutoff_default": "day_before",
            "small_portfolio_option_threshold": int(risk_rules.SMALL_PORTFOLIO_OPTION_THRESHOLD),
            "small_portfolio_option_max_pct": float(risk_rules.SMALL_PORTFOLIO_OPTION_MAX_PCT),
            "universe": universe.catalog_payload(),
            "selection": {"default": AUTO, "ai_review_default": True, "max_active": 3,
                          "recheck_minutes": _selection().recheck_minutes(),
                          "calls_per_ticker_per_hour": _selection().calls_per_hour(1)["per_ticker"]}}


def _selection():
    from . import strategy_selection
    return strategy_selection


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
    keys = row.keys()
    chart_image = bool(row["chart_image"]) if "chart_image" in keys else False
    profile = row["exit_profile"] if "exit_profile" in keys else None
    acknowledged = row["gate_acknowledged"] if "gate_acknowledged" in keys else None
    params = row["params_json"] if "params_json" in keys else None
    from .standing import settings as standing_settings
    limits = standing_settings(connection, run_id)[1] if venues.exists(connection, "standing_versions") else {}
    selection_val = row["selection"] if "selection" in keys else None
    horizon_val = row["horizon"] if "horizon" in keys else None
    horizon_mode = limits.get("horizon_mode") or (
        "auto" if selection_val == AUTO and horizon_val is None and "universe" in limits else "pinned"
    )
    out = dict(strategy=row["strategy"], ignore_news=bool(row["ignore_news"]),
               news_mode="off" if row["ignore_news"] else "auto", supervisor=bool(row["supervisor"]),
               allow_0dte=bool(row["allow_0dte"]), chart_image=chart_image,
               risk_overrides=json.loads(row["risk_overrides"]),
               max_position_pct=limits.get("max_position_pct", float(MAX_POSITION_PCT)),
               horizon=horizon_val,
               horizon_mode=horizon_mode,
               option_expiry_cutoff=limits.get("option_expiry_cutoff") or (
                   "day_before" if limits.get("allow_overnight") else None
               ),
               small_portfolio_options_override=bool(limits.get("small_portfolio_options_override", False)),
               universe=limits.get("universe"),
               exit_profile=json.loads(profile) if profile else None,
               gate_acknowledged=None if acknowledged is None else bool(acknowledged),
               params=json.loads(params) if params is not None else None,
               selection=selection_val,
               ai_review=bool(row["ai_review"]) if "ai_review" in keys else False)
    if "allow_overnight" in limits and limits["allow_overnight"] is not None:
        out["allow_overnight"] = bool(limits["allow_overnight"])
    return out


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


def _option_plan(db_path, facts, cfg, level, crossover, now=None, *, snapshot=None):
    """option_strategy.candidate with the run's allow_0dte, risk_pct, max_contracts, position cap and exits."""
    now = now or datetime.now(UTC)
    o = effective_risk(cfg["risk_overrides"], level)
    rp_cap = risk_rules.risk_profile(level).max_position_pct_cap
    effective_cap = min(o["max_position_pct"], rp_cap)
    if snapshot:
        effective_cap = min(effective_cap, cfg.get("max_position_pct", float(MAX_POSITION_PCT)))
    profile = _run_profile(cfg)
    session_window = _option_session_window(cfg, now)
    if session_window and now.astimezone(UTC) >= session_window[0]:
        return {"reason": _entry_time_refusal(cfg, now) or "Option entry is inside or past the session flatten cutoff."}
    session_cutoff = session_window[1] if session_window else None
    view = dict(facts, allow_0dte=cfg["allow_0dte"], risk_pct=o["risk_pct"], max_contracts=o["max_contracts"] or None,
                max_position_pct=effective_cap,
                horizon=profile.horizon if profile else cfg.get("horizon"),
                option_expiry_cutoff=cfg.get("option_expiry_cutoff"),
                session_cutoff=session_cutoff.isoformat() if session_cutoff else None,
                small_portfolio_options_override=bool(cfg.get("small_portfolio_options_override", False)),
                option_exits={"stop_pct": o["option_stop_pct"], "take_profit_pct": o["option_take_profit_pct"] or None,
                              "trail_pct": o["option_trail_pct"] or None})
    view["sma"] = dict(facts["sma"], crossover=crossover)
    scalp = None
    if snapshot is not None and profile and profile.horizon == "scalp":
        bars = [bar for bar in snapshot["candles"] if bar["timestamp"] <= facts["candle_timestamp"]]
        atr = risk_rules.average_true_range([bar["high"] for bar in bars], [bar["low"] for bar in bars],
                                            [bar["close"] for bar in bars], int(o["atr_period"]))
        interval = INTERVAL_MINUTES.get(facts.get("interval"))
        if not atr or not interval:
            return {"reason": "Completed underlying ATR and the run interval are required for scalp options."}
        bounds = trading_bounds(now, "RTH")
        if not bounds or now < bounds[0] or now >= bounds[1]:
            return {"reason": "Scalp option entries require the regular session."}
        scalp = dict(profile=profile, underlying_atr=atr, time_cutoff=session_cutoff,
                     max_hold_seconds=60 * interval * profile.max_hold_bars if profile.max_hold_bars else None)
    try:
        plan = option_strategy.candidate(db_path, view, now, **({"scalp": scalp} if scalp else {}))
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
    if zero and not scalp:
        account = facts["account"]
        price = Decimal(plan["limit"])
        sized = option_strategy.size_and_plan(
            plan["quote"], price, account["value"], risk_pct=o["risk_pct"], now=now,
            buying_power=min(Decimal(str(account["cash"])), Decimal(str(account["option_power"]))),
            max_contracts=o["max_contracts"] or None, max_position_pct=view["max_position_pct"],
            expiry_cutoff_mode=cfg.get("option_expiry_cutoff"), session_cutoff=session_cutoff,
            small_portfolio_override=bool(cfg.get("small_portfolio_options_override", False)),
            exits={"stop_pct": o["zero_dte_stop_pct"], "take_profit_pct": o["zero_dte_take_profit_pct"] or None,
                   "trail_pct": o["zero_dte_trail_pct"] or None})
        if sized["quantity"] <= 0:
            return {"reason": "Risk budget is smaller than one 0DTE contract's stop loss.", "sizing": sized["sizing"]}
        plan.update(quantity=sized["quantity"], premium=str(price * 100 * sized["quantity"]),
                    exit_plan=sized["exit_plan"].to_dict(), sizing=sized["sizing"])
    return plan


def _enrich(db_path, snapshot, cfg, *, mode, options, level, previous, basis=None, live=False, reseed=False,
            held=(), mixed=False):
    """Evaluate the run's strategy on completed bars and store run policy plus the risk-sizing plan in the
    frozen snapshot facts. Live runs get facts["sizing"] (quantity, dollars at risk, stop distance)."""
    facts = snapshot["facts"]
    name = cfg["strategy"]
    crossover = None
    registry = is_combined(name) or cfg.get("params") is not None
    if registry:
        candle = facts["candle_timestamp"]
        bars = [c for c in snapshot["candles"] if c["timestamp"] <= candle]
        spec = signal_params.to_spec(name, cfg["params"]) if cfg.get("params") is not None else strategy_spec(name)
        record = _signal_record(indicators.evaluate_strategy(spec, bars), candle)
        # After a resume or downtime the stored state is stale: this candle only re-seeds it (no edge).
        crossover = record["crossover"] = None if reseed else _edge(record["signal"], previous)
        facts["strategy_signal"] = {k: record[k] for k in ("strategy", "signal", "score", "regime", "ready", "crossover")}
        facts.setdefault("signals", {})[name] = dict(facts["strategy_signal"])
        # create_snapshot still calculates legacy SMA/EMA/RSI/MACD evidence for older starts. Explicitly
        # parameterized runs authorize from the registry result above, so its different warmup must not be blocked
        # by the legacy explanation.
        legacy_missing = (facts.get("signal") or {}).get("explanation")
        snapshot["missing"] = [item for item in snapshot["missing"]
                               if item not in ("both completed-candle SMAs", legacy_missing)]
        if mode != "openai":
            snapshot["missing"] = [m for m in snapshot["missing"] if m != "both completed-candle SMAs"]
    else:
        record = _mode_record(mode, facts)
        crossover = record["crossover"]
        if reseed:
            crossover = record["crossover"] = None
            for field in ("sma", "signal"):
                if field in facts:
                    facts[field]["crossover"] = None
    exit_position = next((p for p in held if (p["instrument"] == "stock" or options)
                          and p["status"] == "open" and not p["profile"]
                          and crossover == ("down" if p["direction"] == "long" else "up")), None)
    _finish_enrich(db_path, snapshot, cfg, record, crossover, options=options, level=level, basis=basis, live=live,
                   held=held, exit_position=exit_position, unmanaged_sell=crossover == "down" and
                   (mixed or not options) and bool((facts.get("account") or {}).get("shares")))
    return record, crossover


def _finish_enrich(db_path, snapshot, cfg, record, crossover, *, options, level, basis, live,
                   held=(), exit_position=None, unmanaged_sell=False):
    """Run policy, risk sizing and the option plan on the frozen facts, then persist the snapshot."""
    facts = snapshot["facts"]
    facts.update(allow_0dte=cfg["allow_0dte"], risk_overrides=cfg["risk_overrides"], news_mode=cfg["news_mode"])
    _freeze_entry_policy(facts, cfg)
    if live:
        o = effective_risk(cfg["risk_overrides"], level)
        facts.update(risk_level=level or "balanced", risk_pct=o["risk_pct"])
        if basis:
            facts["sizing_basis"] = basis
        if facts.get("close") and facts.get("account"):
            try:
                facts["sizing"] = _stock_sizing(snapshot, _cap_live_position(cfg, level), level)[0]
            except Exception:
                facts["sizing"] = {"quantity": 0, "reason": "Risk sizing unavailable for this candle.",
                                   "reduce_fraction": o["reduce_fraction"]}
    if options and (not live or (crossover and not held and not unmanaged_sell)):
        facts["option_plan"] = _option_plan(db_path, facts, cfg, level, crossover, snapshot=snapshot if live else None)
    if live:
        account = facts.get("account") or {}
        plan = facts.get("option_plan") or {}
        shares = int(account.get("shares") or 0)
        allowed = None
        if not snapshot["missing"] and facts["market_data"] != "constructed":
            if exit_position:
                allowed = dict(action="sell", instrument=exit_position["instrument"], code=exit_position["code"],
                               position_id=exit_position["id"], max_quantity=exit_position["quantity"])
            elif not held and shares and unmanaged_sell:
                allowed = dict(action="sell", instrument="stock", code=facts["symbol"], position_id=None,
                               max_quantity=shares)
            elif not held and not shares and plan.get("action") == "buy":
                allowed = dict(action="buy", instrument="option", code=plan["code"], position_id=None,
                               max_quantity=plan["quantity"])
            elif not held and not shares and crossover == "up" and (not options or facts.get("mixed")):
                quantity = int((facts.get("sizing") or {}).get("quantity") or 0)
                if quantity:
                    allowed = dict(action="buy", instrument="stock", code=facts["symbol"], position_id=None,
                                   max_quantity=quantity)
        facts["allowed_order"] = allowed
    if live and isinstance(facts.get("option_plan"), dict) and facts["option_plan"].get("sizing"):
        record["option_sizing"] = facts["option_plan"]["sizing"]
    if live and facts.get("sizing"):
        record["sizing"] = facts["sizing"]
    with transaction(db_path) as connection:
        connection.execute("UPDATE decision_snapshots SET snapshot_json=? WHERE id=?",
                           (json.dumps(snapshot), snapshot["id"]))


# --- Auto-selected runs (Prompt 78 E): several active strategies per ticker -------------------------------------

def _previous_record(connection, run_id, symbol):
    row = connection.execute("SELECT signal_json FROM automation_signals WHERE run=? AND symbol=?",
                             (run_id, symbol)).fetchone()
    return json.loads(row[0]) if row else None


def _position_direction(row):
    """'long' for stock and call positions, 'short' (bearish exposure) for puts."""
    if row["instrument"] != "option":
        return "long"
    try:
        return "short" if option_chain.contract(row["code"])["kind"] == "PUT" else "long"
    except Exception:
        return "long"


def _auto_positions(connection, run_id, symbol):
    """Active positions this run opened on ``symbol`` with the strategy that opened each (indexed read)."""
    if not venues.exists(connection, "automation_positions"):
        return []
    keys = _columns(connection, "automation_positions")
    rows = connection.execute(
        "SELECT * FROM automation_positions WHERE run=? AND symbol=? AND status IN ('pending','open','exiting','error')",
        (run_id, symbol)).fetchall()
    from .standing import position_settings

    def profile_managed(row):
        if row["exit_state"]:
            return True
        if row["instrument"] != "option" or _plan_of(row).premium_atr is None:
            return False
        profile = _run_profile(position_settings(connection, row) or _settings(connection, run_id))
        return bool(profile and profile.horizon == "scalp" and not profile.signal_reversal)

    return [{"strategy": row["entry_strategy"] if "entry_strategy" in keys else None,
             "params": json.loads(row["entry_params"]) if "entry_params" in keys and row["entry_params"] else None,
             "profile": profile_managed(row), "direction": _position_direction(row), "status": row["status"],
             "id": row["id"], "code": row["code"], "instrument": row["instrument"], "quantity": row["quantity"]}
            for row in rows]


def _columns(connection, table):
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def _label(name):
    from .strategy_selection import strategy_label
    return strategy_label(name)


def auto_decision(edges, active, *, managed=(), shares=0, options=False, states=None, regimes=None, risk_level=None):
    """Pure Tier-1 combination of per-strategy edges for one ticker and candle.

    ``edges`` maps every evaluated strategy to "up", "down" or None; ``active`` lists the selected strategies with
    the primary (top-ranked) first; ``managed`` lists this run's open positions on the ticker with their entry
    strategy. Optional ``states`` ({name: -1|0|1}), ``regimes`` ({name: str}) and ``risk_level`` enforce
    correlated-group awareness and conservative/balanced/aggressive entry criteria within hard limits.

    Returns {direction, fired, reason, conflict, exit, groups_fired, opposing, skip_category}. Rules:
    * a managed position never adds (no pyramiding); it exits only on its OWN entry strategy's opposite edge, even
      when that strategy is no longer selected; exit-profile positions exit through the exit engine only;
    * up and down edges among the active strategies on one candle are a conflict: no new entry and no sale of
      shares this run did not open;
    * shares this run did not open are sold only on the primary strategy's down edge;
    * flat: up edges enter (subject to risk-level opposition/regime gates when states/regimes are supplied);
      down edges open a put in options mode and do nothing for shares.
    A selection change never closes anything: closing is always a strategy or exit-engine decision."""
    rp = risk_rules.risk_profile(risk_level) if risk_level else None
    ups = [name for name in active if edges.get(name) == "up"]
    downs = [name for name in active if edges.get(name) == "down"]
    conflict = bool(ups and downs)
    out = {"direction": None, "fired": [], "conflict": conflict, "exit": False,
           "groups_fired": [], "opposing": [], "skip_category": None}
    if managed:
        primary = active[0] if active else None
        for position in managed:
            if position.get("profile") or position.get("status", "open") != "open":
                continue
            name = position.get("strategy") or primary
            want = "down" if position.get("direction", "long") == "long" else "up"
            if name and position.get("entry_edge", edges.get(name)) == want:
                return dict(out, direction=want, fired=[name], exit=True, position=position,
                            groups_fired=[indicators.strategy_group(name)],
                            reason=f"{_label(name)} signalled {want}: the exit rule of the strategy that opened the "
                                   "position.")
        if all(position.get("profile") for position in managed):
            return dict(out, skip_category="managed_holding",
                        reason="Holding a position the exit engine manages under its exit profile. No new entry "
                               "while holding.")
        names = sorted({_label(p.get("strategy") or primary or "") for p in managed if not p.get("profile")})
        return dict(out, skip_category="managed_holding",
                    reason=f"Holding a position opened by {', '.join(n for n in names if n) or 'this run'}; no "
                           "exit signal from it. No new entry while holding.")
    if conflict:
        return dict(out, skip_category="signal_conflict",
                    reason="Conflicting signals: " + ", ".join(_label(n) for n in ups) + " up; "
                           + ", ".join(_label(n) for n in downs) + " down. No new entry.")
    if shares:
        primary = active[0] if active else None
        if primary and edges.get(primary) == "down":
            return dict(out, direction="down", fired=[primary], exit=True,
                        groups_fired=[indicators.strategy_group(primary)],
                        reason=f"{_label(primary)} (primary) signalled down on shares this run did not open.")
        if downs:
            return dict(out, skip_category="non_primary_sell",
                        reason=", ".join(_label(n) for n in downs) + " signalled down; only the primary "
                               f"strategy ({_label(primary)}) sells shares this run did not open.")

    def check_entry(direction, fired):
        groups = list(dict.fromkeys(indicators.strategy_group(n) for n in fired))
        want_state = 1 if direction == "up" else -1
        opposing = []
        if isinstance(states, dict) and rp is not None and rp.require_no_opposition:
            fired_groups = set(groups)
            # Mean-reversion pullbacks intentionally enter while a slower trend strategy may still be cooling;
            # otherwise block entries when an active strategy in a distinct style group holds the opposite state.
            pure_reversion = all(indicators.strategy_group(n) == "mean_reversion" for n in fired)
            opposing = [
                n for n in active
                if n not in fired and states.get(n) == -want_state
                and (not pure_reversion or indicators.strategy_group(n) == "mean_reversion")
                and (indicators.strategy_group(n) not in fired_groups or rp.level == "conservative")
            ]
            if opposing:
                return dict(out, groups_fired=groups, opposing=opposing, skip_category="opposing_active_state",
                            reason=f"Skipped ({rp.level} risk): {', '.join(_label(n) for n in fired)} signalled "
                                   f"{direction}, but active {', '.join(_label(n) for n in opposing)} remains "
                                   f"{'bearish' if want_state > 0 else 'bullish'}.")
        if rp is not None and rp.require_favorable_regime and isinstance(regimes, dict):
            fired_regimes = {regimes.get(n) for n in fired if regimes.get(n) not in (None, "unknown")}
            trend_only = all(indicators.strategy_group(n) in ("trend_ma", "trend_directional", "structure_breakout")
                             for n in fired)
            if trend_only and "range" in fired_regimes and len(groups) < 2:
                return dict(out, groups_fired=groups, skip_category="unfavorable_regime",
                            reason=f"Skipped ({rp.level} risk): {', '.join(_label(n) for n in fired)} signalled "
                                   f"{direction} during a range regime without independent confirmation.")
        if rp is not None and rp.require_multi_confirm and len(active) >= 2:
            active_groups = {indicators.strategy_group(n) for n in active}
            primary = active[0]
            if len(active_groups) >= 2 and primary not in fired and len(groups) < 2:
                return dict(out, groups_fired=groups, skip_category="insufficient_confirmation",
                            reason=f"Skipped ({rp.level} risk): secondary {', '.join(_label(n) for n in fired)} "
                                   f"signalled {direction} without primary ({_label(primary)}) or multi-group confirmation.")
        group_note = f" ({len(groups)} style group{'s' if len(groups) != 1 else ''}: {', '.join(groups)})" if len(fired) > 1 else ""
        return dict(out, direction=direction, fired=fired, groups_fired=groups,
                    reason=", ".join(_label(n) for n in fired) + f" signalled {direction}{group_note}.")

    if ups:
        return check_entry("up", ups)
    if downs and options:
        return check_entry("down", downs)
    if downs:
        return dict(out, skip_category="short_disabled_shares",
                    reason=", ".join(_label(n) for n in downs) + " signalled down while flat. No order.")
    if not active:
        return dict(out, skip_category="watch_only",
                    reason="Watch-only: no strategy is active for this ticker until the owner confirms one.")
    return dict(out, skip_category="no_signal",
                reason="No entry or exit signal from " + ", ".join(_label(n) for n in active) + ".")


def _variant_state_key(interval, name, serialized):
    """Canonical signal-state key scoped to both candle interval and strategy variant."""
    return json.dumps((str(interval or ""), name, serialized), separators=(",", ":"))


def _enrich_auto(db_path, snapshot, cfg, *, selection, held, previous, options, level, basis=None, live=False):
    """Evaluate every active strategy (plus the entry strategy of each open position) on completed bars, combine the
    edges (auto_decision) and freeze the result as facts["authorizing"]. Pure Python, no model call."""
    from .strategy_selection import spec_for, variant_key
    facts = snapshot["facts"]
    candle = facts["candle_timestamp"]
    interval = str(facts.get("interval") or (selection or {}).get("interval") or "")
    bars = [c for c in snapshot["candles"] if c["timestamp"] <= candle]
    active_members = (selection or {}).get("active") or [] if (selection or {}).get("status") == "active" else []
    active_variants = {m["strategy"]: variant_key(m["strategy"], m.get("params")) for m in active_members}
    evaluated = dict.fromkeys(active_variants.values())
    position_variants = {p["id"]: variant_key(p["strategy"], p.get("params")) for p in held or []
                         if p.get("strategy")}
    evaluated.update(dict.fromkeys(position_variants.values()))
    prior_states = (previous or {}).get("variant_states") or {}
    prior_interval = (previous or {}).get("interval")
    interval_switched = bool(
        previous is not None and interval and prior_interval and str(prior_interval) != interval
    )
    first = previous is None
    # Resume, downtime-continue (Prompt 79 E2), or timeframe switch: every state re-seeds from current completed
    # bars on this candle, so neither a missed paused edge nor a cross-timeframe state mismatch can fabricate an order.
    reseed = bool((previous or {}).get("reseed"))
    states, regimes, edges, signals, votes = {}, {}, {}, {}, []
    variant_states, variant_regimes, variant_edges = {}, {}, {}
    for name, serialized in evaluated:
        params = json.loads(serialized)
        variant = _variant_state_key(interval, name, serialized)
        try:
            result = indicators.evaluate_strategy(spec_for(name, params), bars)
            state, ready, regime = int(result["signal"]), bool(result["ready"]), result.get("regime", "unknown")
            reasons = list(result.get("reasons") or [])[:3]
        except Exception as error:      # one broken strategy never blocks the others
            state, ready, regime, reasons = 0, False, "unknown", [f"Evaluation failed ({type(error).__name__})."]
        if reseed or interval_switched:
            edge = None
        elif first:
            edge = _edge(state, None)
        elif variant in prior_states:
            edge = _edge(state, prior_states[variant])
        else:
            edge = None     # newly selected or new interval: seeded now, needs a fresh transition on this timeframe
        edge = edge if ready else None
        variant_states[variant], variant_regimes[variant], variant_edges[(name, serialized)] = state, regime, edge
        if name in active_variants and active_variants[name] != (name, serialized):
            continue
        states[name], regimes[name], edges[name] = state, regime, edge
        signals[name] = {"crossover": edges[name], "signal": state, "ready": ready, "regime": regime,
                         "params": params, "label": _label(name)}
        votes.append({"name": name, "signal": state, "ready": ready, "regime": regime, "edge": edges[name],
                      "reason": "; ".join(str(r) for r in reasons)[:200]})
    shares = int((facts.get("account") or {}).get("shares") or 0)
    stock_allowed = not options or facts.get("mixed")
    managed = [dict(p, entry_edge=variant_edges[position_variants[p["id"]]]) if p["id"] in position_variants
               else p for p in held or []]
    decision = auto_decision(edges, [m["strategy"] for m in active_members], managed=managed,
                             shares=shares if stock_allowed else 0,
                             options=options, states=states, regimes=regimes, risk_level=level)
    if reseed:
        decision["reason"] = ("Re-seeded after the pause: strategy states were recorded from current completed bars. "
                              "Missed signals are not replayed; the next fresh transition can trade.")
    elif interval_switched:
        decision["reason"] = (
            f"Re-seeded after timeframe switch ({prior_interval} -> {interval}): strategy states were recorded from "
            f"current completed {interval} bars; the next fresh transition can trade."
        )
    fired = decision["fired"]
    decision["label"] = " + ".join(_label(n) for n in fired) if fired else "Selected strategies"
    crossover = decision["direction"]
    facts["signals"] = signals
    facts["authorizing"] = {
        "direction": crossover, "strategies": fired, "params": {n: signals[n]["params"] for n in fired},
        "groups": decision.get("groups_fired") or [], "opposing": decision.get("opposing") or [],
        "skip_category": decision.get("skip_category"),
        "label": decision["label"], "reason": decision["reason"], "conflict": decision["conflict"],
        "exit": decision["exit"], "active": [m["strategy"] for m in active_members],
        "selection_source": (selection or {}).get("source"), "selection_status": (selection or {}).get("status"),
        "selection_id": (selection or {}).get("id"),
    }
    value = 1 if crossover == "up" else -1 if crossover == "down" else 0
    facts["strategy_signal"] = {"strategy": AUTO, "signal": value, "score": float(value),
                                "regime": regimes.get(fired[0]) if fired else "unknown",
                                "ready": any(v["ready"] for v in votes), "crossover": crossover}
    # The legacy SMA evidence is informational for auto runs; only the registry results above authorize.
    legacy_missing = (facts.get("signal") or {}).get("explanation")
    snapshot["missing"] = [m for m in snapshot["missing"] if m not in ("both completed-candle SMAs", legacy_missing)]
    record = {"strategy": AUTO, "signal": value, "score": float(value), "interval": interval,
              "regime": regimes.get(fired[0]) if fired else (next(iter(regimes.values()), "unknown")),
              "ready": any(v["ready"] for v in votes), "votes": votes, "reasons": [decision["reason"]],
              "candle": candle, "crossover": crossover, "states": states, "regimes": regimes,
              "variant_states": variant_states, "variant_regimes": variant_regimes,
              "reseeded": bool(reseed or interval_switched),
              "active": [m["strategy"] for m in active_members], "conflict": decision["conflict"]}
    _finish_enrich(db_path, snapshot, cfg, record, crossover, options=options, level=level, basis=basis, live=live,
                   held=held, exit_position=decision.get("position"),
                   unmanaged_sell=bool(decision["exit"] and not decision.get("position")))
    return record, crossover, decision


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
    """True while the exit engine owns a position on ``symbol`` in this run, so no new entry opens on it. ``error``
    (exit failed MAX_EXIT_ATTEMPTS times) stays owned: the exit engine retries it every ERROR_RETRY_SECONDS."""
    return connection.execute(
        "SELECT 1 FROM automation_positions WHERE run=? AND symbol=? AND status IN ('pending','open','exiting','error')",
        (run_id, symbol)).fetchone() is not None


def _book_entry_position(connection, book, symbol):
    return connection.execute(
        "SELECT 1 FROM automation_positions WHERE book=? AND symbol=? AND status IN ('pending','open','exiting','error')",
        (book, symbol)).fetchone()


MAX_OPEN_POSITIONS = 5
MAX_POSITION_PCT = Decimal("0.20")


def _entry_refusal(connection, book, symbol, *, job=None):
    """Read the shared book/ticker fence in the same write transaction that reserves the entry."""
    from . import standing
    refusal = standing.entry_refusal(connection, book, datetime.now(UTC), job=job)
    if refusal:
        return refusal
    if _book_entry_position(connection, book, symbol):
        return "This portfolio already has managed exposure on this ticker."
    pending = connection.execute(
        """SELECT 1 FROM tickets t JOIN paper_automation_jobs j ON j.id=t.job
           WHERE t.book=? AND j.symbol=? AND t.side='BUY' AND t.job IS NOT NULL
           AND t.status NOT IN ('filled','cancelled','canceled','rejected','expired','failed')""",
        (book, symbol)).fetchone()
    if pending:
        return "This portfolio has an unresolved entry on this ticker."
    link = venues.linked(connection, book)
    if not link:
        shares = position(connection, book, symbol)
        if shares and int(shares["shares"]) > 0:
            return "This portfolio already holds shares on this ticker."
        for row in connection.execute("SELECT code FROM contracts WHERE book=? AND qty>0", (book,)):
            if option_chain.contract(row["code"])["underlying"] == symbol:
                return "This portfolio already holds a contract on this ticker."
    codes = {row[0] for row in connection.execute(
        """SELECT code FROM automation_positions WHERE book=? AND status IN ('pending','open','exiting','error')""",
        (book,))}
    codes.update(row[0] for row in connection.execute(
        """SELECT code FROM tickets WHERE book=? AND job IS NOT NULL AND side='BUY'
           AND status NOT IN ('filled','cancelled','canceled','rejected','expired','failed')""", (book,)))
    if link:
        remote = json.loads(link["snapshot"])
        codes.update(p["symbol"] for p in remote.get("position_details", ()) if float(p["shares"]) > 0)
        # Include broker BUYs placed outside this engine when the snapshot can identify their side.
        codes.update(o["code"] for o in remote.get("broker_orders", ())
                     if o["side"] == "BUY" and o["status"] not in venues.TERMINAL_ORDER_STATUSES)
    else:
        codes.update(p["symbol"] for p in paper_holdings(connection, book) if p["shares"] > 0)
        codes.update(row[0] for row in connection.execute("SELECT code FROM contracts WHERE book=? AND qty>0", (book,)))
    held_underlyings = set()
    for code in codes:
        try:
            held_underlyings.add(option_chain.contract(code)["underlying"])
        except Exception:
            held_underlyings.add(str(code).upper())
    overlap = ticker_ranking.overlap_with_held(symbol, held_underlyings)
    if overlap:
        return overlap["reason"]
    rp = risk_rules.risk_profile(risk_level(connection, book) if venues.exists(connection, "paper_risk") else "balanced")
    limit = min(standing.portfolio_setting(connection, book, "max_positions", MAX_OPEN_POSITIONS), rp.max_positions_cap)
    if len(codes) >= limit:
        return f"This portfolio has reached its {limit}-position cap (including reserved entries)."
    return None


def _effective_max_position_pct(connection, book, level=None):
    """Shared effective position notional cap: tightest of standing portfolio cap and risk-profile cap."""
    from . import standing
    standing_cap = Decimal(str(standing.portfolio_setting(connection, book, "max_position_pct", MAX_POSITION_PCT)))
    resolved_level = level if level is not None else (
        risk_level(connection, book) if venues.exists(connection, "paper_risk") else "balanced"
    )
    rp_cap = Decimal(str(risk_rules.risk_profile(resolved_level).max_position_pct_cap))
    return min(standing_cap, rp_cap)


def _cap_live_position(cfg, level):
    overrides = cfg["risk_overrides"]
    rp = risk_rules.risk_profile(level)
    cap = min(effective_risk(overrides, level)["max_position_pct"],
              cfg.get("max_position_pct", float(MAX_POSITION_PCT)),
              rp.max_position_pct_cap)
    return dict(cfg, risk_overrides=dict(overrides, max_position_pct=cap))


def _position_size_refusal(connection, book, price, qty, *, option=False):
    from . import standing
    link = venues.linked(connection, book)
    basis = json.loads(link["snapshot"]).get("value") if link else (portfolio_equity(connection, book) or {}).get("equity")
    equity = risk_rules._dec(basis)
    multiplier = risk_rules.OPTION_MULTIPLIER if option else risk_rules.STOCK_MULTIPLIER
    if equity is None or equity <= 0:
        return "Current portfolio equity is unavailable."
    cap = _effective_max_position_pct(connection, book)
    if (
        option
        and int(qty) == 1
        and equity < risk_rules.SMALL_PORTFOLIO_OPTION_THRESHOLD
        and standing.portfolio_setting(connection, book, "small_portfolio_options_override", False)
    ):
        cap = max(cap, risk_rules.SMALL_PORTFOLIO_OPTION_MAX_PCT)
    if Decimal(str(price)) * qty * multiplier > equity * cap:
        return f"The order would exceed {cap:.0%} of current portfolio equity."
    return None


def _selection_entry_refusal(connection, job, facts):
    from . import strategy_selection as selection
    from . import standing
    authorized = facts.get("authorizing")
    if not authorized:
        return None
    if standing.armed(connection) and standing.forced_strategies(
            connection, job["run_id"], datetime.now(UTC)).intersection(authorized.get("strategies", [])):
        return "The authorizing strategy reached its session stop-out limit."
    row = selection._latest_row(connection, job["run_id"], job["symbol"])
    if not row or row["id"] != authorized.get("selection_id") or row["evidence_revision"] != (
            selection.evidence_revision(connection, job["symbol"], row["horizon"])):
        selection.SUPERVISOR.request(job["run_id"], job["symbol"])
        return "Strategy evidence changed before submission. The ticker needs a fresh check."
    state = selection._row_state(row)
    if selection.is_expired(state, datetime.now(UTC)):
        selection.SUPERVISOR.request(job["run_id"], job["symbol"])
        return "AI strategy selection expired; waiting for a fresh check before opening a new entry."
    return None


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
            value = Decimal(str(mark)) * risk_rules.OPTION_MULTIPLIER * qty if mark is not None else Decimal(str(basis or 0))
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
    profile = _run_profile(cfg)
    if profile:
        profile = exits.risk_adjusted_profile(profile, level)
    # With an exit profile the stop and trail come from the profile's ATR multiples: the same distance sizes the
    # entry and places the stop (risk.atr_stop_distance), so dollars at risk match the stop that is managed.
    stop_mult = profile.stop_atr if profile else o["stock_stop_atr_mult"]
    trail_mult = (profile.trail_atr if profile else o["stock_trail_atr_mult"]) or None
    distance, basis_kind = risk_rules.atr_stop_distance(atr, stop_mult), "atr"
    if not distance or distance >= close:
        distance, basis_kind = close * o["stock_stop_pct"], "pct"
    trail = risk_rules.atr_stop_distance(atr, trail_mult) if atr and trail_mult else None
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


def _stock_quote_gate(connection, symbol, now, interval=None):
    """(gates, refusal) for a live STOCK entry: risk.entry_gates with risk.stock_limits_for(horizon of ``interval``)
    (STOCK_LIMITS for scalp and intraday, SWING_STOCK_LIMITS for daily bars) on the newest stored
    Level 1 observation (bid, ask, bid_size, ask_size, last, quote_time_ms, recv_ts_ms, delay flags).

    Fails closed and never raises: a missing, stale, delayed, crossed, one-sided or too-wide quote returns a
    refusal naming every failed check. One indexed lookup of the newest row (no history scan)."""
    try:
        trade = _last_trade(connection, symbol)
        row = connection.execute("SELECT source_message_json FROM observations WHERE id=?",
                                 (trade["id"],)).fetchone() if trade else None
        quote = json.loads(row[0]) if row else None
        if not isinstance(quote, dict):
            reasons = [{"code": "no_quote", "message": f"No Level 1 quote is stored for {symbol}."}]
            gates = {"ok": False, "evaluated": True, "reasons": reasons, "metrics": {}}
        else:
            horizon = exits.horizon_for_interval(interval) if interval else None
            gates = dict(risk_rules.entry_gates(quote, now=now, limits=risk_rules.stock_limits_for(horizon)).to_dict(),
                         evaluated=True)
    except Exception as error:     # fail closed: a gate that cannot be evaluated blocks the entry
        reasons = [{"code": "gate_error", "message": f"The Level 1 quote could not be checked ({type(error).__name__})."}]
        gates = {"ok": False, "evaluated": True, "reasons": reasons, "metrics": {}}
    gates["limits"] = "stock"
    if gates["ok"]:
        return gates, None
    detail = "; ".join(str(reason["message"]) for reason in gates["reasons"])
    return gates, f"Stock entry blocked by the Level 1 quote gate: {detail}"[:400]


def _live_stock_entry(connection, symbol, snapshot, cfg, level):
    """_stock_entry for a live run, behind the policy refusals and then the Level 1 quote gate (fail closed)."""
    refusal = _overnight_refusal(cfg)
    if refusal:
        return 0, refusal
    gates, refusal = _stock_quote_gate(connection, symbol, datetime.now(UTC),
                                       interval=((snapshot or {}).get("facts") or {}).get("interval"))
    if refusal:
        return 0, refusal
    return _stock_entry(snapshot, _cap_live_position(cfg, level), level, gates=gates)


def _stock_entry(snapshot, cfg, level, order_size=None, gates=None):
    """(quantity, entry) for a long stock entry: ATR stop (pct fallback), R take-profit, ATR trail.

    Quantity is risk-based (see _stock_sizing). ``order_size`` is accepted for compatibility and ignored.
    ``gates`` is the passed Level 1 quote gate (_stock_quote_gate) recorded on the position.
    Returns (0, reason) when nothing can be bought within risk, cash or the position cap.
    """
    refusal = _overnight_refusal(cfg)
    if refusal:
        return 0, refusal
    profile = _run_profile(cfg)
    if profile:
        profile = exits.risk_adjusted_profile(profile, level)
    sizing, distance, trail, atr = _stock_sizing(snapshot, cfg, level)
    qty = sizing["quantity"]
    if qty <= 0:
        return 0, sizing["reason"] or "Risk sizing allows no shares for this entry."
    o = effective_risk(cfg["risk_overrides"], level)
    close = float(snapshot["facts"]["close"])
    gates = gates or {"ok": True, "reasons": [], "evaluated": False,
                      "note": "No Level 1 gate was evaluated for this entry (replay or post-route tracking)."}
    if not profile:
        plan = risk_rules.build_exit_plan(close, stop_distance=distance,
                                          take_profit_r=o["stock_take_profit_r"] or None, trail_distance=trail)
        return qty, {"plan": plan, "sizing": sizing, "gates": gates}
    target = close + atr * profile.target_atr if profile.target_atr is not None and atr else None
    plan = risk_rules.build_exit_plan(close, stop_distance=distance, take_profit=target, trail_distance=trail)
    state = exits.ExitState("long", close, float(qty), float(qty), distance, plan.stop_loss, close,
                            target=plan.take_profit)
    exit_state = {"horizon": profile.horizon, "profile": profile.to_dict(), "state": state.to_dict(),
                  "atr": atr, "interval": snapshot["facts"].get("interval"),
                  "entry_candle": snapshot["facts"].get("candle_timestamp"),
                  "cost_allowance": 2 * float(o["stock_slippage"] or 0), "pending": None}
    if "allow_overnight" in cfg and cfg["allow_overnight"] is not None:
        exit_state["allow_overnight"] = bool(cfg["allow_overnight"])
    return qty, {"plan": plan, "sizing": sizing, "gates": gates, "exit_state": exit_state}


def _sell_refusal(connection, run_id, symbol):
    """Why a strategy or reviewed SELL must not be sent for ``symbol`` in this run, or None.

    The exit engine alone exits positions managed by an exit profile (signal_reversal is the profile's own
    rule), and no second exit order is sent while one exit order for a managed position is still pending."""
    rows = connection.execute(
        "SELECT status, exit_state FROM automation_positions WHERE run=? AND symbol=? "
        "AND status IN ('pending','open','exiting','error')", (run_id, symbol)).fetchall() if venues.exists(
            connection, "automation_positions") else []
    if any(row["status"] == "error" for row in rows):
        return ("The exit engine owns this position: its exit failed and the exit engine retries it "
                "(manual action may be required).")
    if any(row["exit_state"] for row in rows):
        return "The exit engine manages this position's exits under its exit profile."
    if any(row["status"] == "exiting" for row in rows):
        return "An exit order for the managed position is still pending."
    return None


def _open_fixed_plan(connection, run_id, symbol):
    return venues.exists(connection, "automation_positions") and connection.execute(
        "SELECT 1 FROM automation_positions WHERE run=? AND symbol=? AND instrument='stock' AND venue='local' "
        "AND status='open' AND exit_state IS NULL", (run_id, symbol)).fetchone() is not None


def _clear_exit_dispatch(connection, position_id):
    connection.execute(
        "UPDATE automation_positions SET sizing=json_remove(sizing,'$.exit_dispatch_ref','$.exit_fill') WHERE id=?",
        (position_id,),
    )


def _claim_for_exit(connection, run_id, symbol, order_id, why):
    """Record a submitted strategy SELL as the exit order of the run's open fixed-plan stock position, so the exit
    engine settles it and cannot route a second SELL while it is pending (its claim needs status 'open')."""
    if not venues.exists(connection, "automation_positions"):
        return
    connection.execute(
        """UPDATE automation_positions SET status='exiting', exit_order=?, exit_reason='signal_reversal', exit_at=?,
           note=?, exit_attempts=exit_attempts+1, sizing=json_remove(sizing,'$.exit_dispatch_ref','$.exit_fill')
           WHERE run=? AND symbol=? AND instrument='stock' AND venue='local'
           AND status='open' AND exit_state IS NULL""",
        (order_id, stamp(datetime.now(UTC)), f"{why}: sell order {order_id}.", run_id, symbol))


def _webull_claim_note(why, job_id):
    return f"{why}: Webull route {job_id}."


def _claim_webull_exit(connection, run_id, symbol, job_id, why):
    """Fence a Webull-routed fixed-plan SELL before the network submission.

    The transaction commits before ``option_strategy.route`` performs any network I/O. A simultaneous stop pass
    therefore sees ``exiting`` and cannot submit a second SELL. The route result later supplies the ticket ref or
    releases this claim after a definite pre-submission failure.
    """
    if not venues.exists(connection, "automation_positions"):
        return False
    claimed = connection.execute(
        """UPDATE automation_positions SET status='exiting', exit_reason='signal_reversal', exit_at=?, note=?,
           exit_attempts=exit_attempts+1, sizing=json_remove(sizing,'$.exit_dispatch_ref','$.exit_fill')
           WHERE run=? AND symbol=? AND instrument='stock' AND venue='webull'
           AND status='open' AND exit_state IS NULL RETURNING id""",
        (stamp(datetime.now(UTC)), _webull_claim_note(why, job_id), run_id, symbol),
    ).fetchone()
    return bool(claimed)


def _finish_webull_exit_claim(db_path, run_id, job_id, why="Reviewed sell decision"):
    """Attach the routed ticket to its pre-claim, or release a claim that produced no durable SELL ticket."""
    with transaction(db_path) as connection:
        return _settle_route_claim(connection, run_id, job_id, why)


def _settle_route_claim(connection, run_id, job_id, why):
    note = _webull_claim_note(why, job_id)
    row = connection.execute(
        """SELECT id FROM automation_positions WHERE run=? AND status='exiting'
           AND ((venue='webull' AND instrument='stock') OR id=(
               SELECT position FROM scanner_exit_targets WHERE job=?))
           AND exit_state IS NULL AND exit_order IS NULL AND exit_ref IS NULL AND note=?""",
        (run_id, job_id, note),
    ).fetchone()
    if not row:
        return None
    ticket = connection.execute("SELECT id, side, status FROM tickets WHERE job=?", (job_id,)).fetchone() \
        if venues.exists(connection, "tickets") else None
    if ticket and ticket["side"] == "SELL" and ticket["status"] not in TERMINAL_TICKET:
        _update(connection, row["id"], "exiting", exit_ref=ticket["id"],
                note=f"{why}: sell ticket {ticket['id']} ({ticket['status']})."[:400])
        return ticket["id"]
    reason = "no durable SELL ticket" if not ticket else f"ticket {ticket['status']}"
    _update(connection, row["id"], "exiting", status="open", exit_at=None, exit_ref=None, exit_reason=None,
            note=f"SELL submission failed ({reason}); a later exit may retry."[:400])
    _clear_exit_dispatch(connection, row["id"])
    return None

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
                     order_id=None, ref=None, opened_at=None, exit_state=None):
    plan = plan if isinstance(plan, dict) else plan.to_dict()
    connection.execute(
        """INSERT INTO automation_positions (id, run, book, symbol, code, instrument, venue, quantity, entry_price,
           exit_plan, high_water, sizing, gates, entry_job, entry_order, entry_ref, created_at, opened_at, status,
           exit_state)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (uuid4().hex, run["id"], run["book"], job["symbol"], code, instrument, venue, int(quantity), str(entry_price),
         json.dumps(plan), float(entry_price) if opened_at else None, json.dumps(sizing), json.dumps(gates),
         job["id"], order_id, ref, stamp(datetime.now(UTC)), opened_at, "open" if opened_at else "pending",
         json.dumps(exit_state) if exit_state else None))
    _tag_entry_strategy(connection, job)


def _tag_entry_strategy(connection, job):
    """Auto-selected runs: remember which strategy opened the position (from the frozen facts) so its exits follow
    that strategy after the selection changes. One primary-key snapshot read."""
    snapshot_id = job["snapshot_id"] if "snapshot_id" in job.keys() else None
    if not snapshot_id or "entry_strategy" not in _columns(connection, "automation_positions"):
        return
    snapshot = _snapshot(connection, snapshot_id)
    authorizing = ((snapshot or {}).get("facts") or {}).get("authorizing") or {}
    fired = authorizing.get("strategies") or []
    if not fired:
        return
    params = (authorizing.get("params") or {}).get(fired[0])
    connection.execute("UPDATE automation_positions SET entry_strategy=?, entry_params=? WHERE entry_job=?",
                       (fired[0], json.dumps(params) if params is not None else None, job["id"]))


def _rebase(plan, instrument, fill):
    """Rebase percent plans proportionally and ATR plans by their absolute price distances."""
    plan = risk_rules.ExitPlan.from_dict(plan) if isinstance(plan, dict) else plan
    fill = float(fill)
    if not fill or abs(fill - plan.entry_price) < 1e-9:
        return plan
    if instrument == "option" and plan.premium_atr is None:
        ratio = fill / plan.entry_price
        move = lambda v: None if v is None else round(v * ratio, 10)
        trail = move(plan.trail_distance)
    else:
        delta = fill - plan.entry_price
        move = lambda v: None if v is None else round(v + delta, 10)
        trail = plan.trail_distance
    return _dc_replace(plan, entry_price=fill, stop_loss=max(0.01, move(plan.stop_loss)),
                       take_profit=move(plan.take_profit), trail_distance=trail)


def _run_profile(cfg):
    """The run's ExitProfile, or None when the run has no horizon (fixed ExitPlan behaviour)."""
    data = (cfg or {}).get("exit_profile")
    return exits.ExitProfile.from_dict(data) if data else None


def overnight_disabled_by_env():
    """Server-side kill-switch: blocks overnight holds globally even if a run opts in."""
    return (
        os.environ.get("INVEST_DISABLE_OVERNIGHT") == "1"
        or os.environ.get("INVEST_ALLOW_OVERNIGHT") == "0"
    )


def overnight_allowed():
    """Legacy env opt-in for runs that do not specify an explicit per-run allow_overnight flag."""
    return os.environ.get("INVEST_ALLOW_OVERNIGHT") == "1" and not overnight_disabled_by_env()


def overnight_permitted(cfg=None):
    """Whether overnight carry is permitted for ``cfg`` (honors server kill-switch, per-run flag, then legacy env)."""
    if overnight_disabled_by_env():
        return False
    if isinstance(cfg, dict) and "allow_overnight" in cfg and cfg["allow_overnight"] is not None:
        return bool(cfg["allow_overnight"])
    return overnight_allowed()


def _symbol_cfg(cfg, *, selection=None, interval=None):
    """In Unified Auto-Horizon mode, materialize this ticker's concrete horizon and ExitProfile from its selection."""
    if not cfg or cfg.get("horizon_mode") != "auto":
        return cfg
    sym_horizon = (
        (selection or {}).get("horizon")
        or (exits.horizon_for_interval(interval) if interval else None)
        or "intraday"
    )
    allow_overnight = overnight_permitted(cfg)
    profile = exits.default_profile(sym_horizon)
    if not allow_overnight:
        profile = _dc_replace(profile, flatten="session_close")
    elif sym_horizon == "intraday":
        profile = _dc_replace(profile, flatten="none")
    return dict(cfg, horizon=sym_horizon, exit_profile=profile.to_dict(), allow_overnight=allow_overnight)


def _freeze_entry_policy(facts, cfg):
    """Freeze the resolved ticker exit profile & overnight/cutoff policy inside snapshot facts."""
    if not isinstance(facts, dict) or not isinstance(cfg, dict):
        return
    policy = {
        "horizon_mode": cfg.get("horizon_mode"),
        "horizon": cfg.get("horizon"),
        "exit_profile": cfg.get("exit_profile"),
        "option_expiry_cutoff": cfg.get("option_expiry_cutoff"),
    }
    if "allow_overnight" in cfg and cfg["allow_overnight"] is not None:
        policy["allow_overnight"] = bool(cfg["allow_overnight"])
    facts["entry_policy"] = policy


def _entry_cfg(cfg, facts=None, *, connection=None, run_id=None, symbol=None, interval=None):
    """Resolve the concrete ticker config for entry validation and position reservation.

    Prefers the frozen ``facts['entry_policy']`` captured when the candle was evaluated (so Webull order
    validation and post-route position reservation never fall back to an empty Auto-Horizon base exit_profile),
    while still honoring server-side overnight kill-switches. Falls back to ``_symbol_cfg`` for older snapshots.
    """
    if not cfg:
        return cfg
    out = dict(cfg)
    policy = (facts or {}).get("entry_policy") if isinstance(facts, dict) else None
    if isinstance(policy, dict) and policy.get("exit_profile") is not None:
        out["horizon"] = policy.get("horizon") or out.get("horizon")
        out["exit_profile"] = policy["exit_profile"]
        if policy.get("option_expiry_cutoff") is not None:
            out["option_expiry_cutoff"] = policy["option_expiry_cutoff"]
        if "allow_overnight" in policy and policy["allow_overnight"] is not None:
            out["allow_overnight"] = bool(policy["allow_overnight"]) and not overnight_disabled_by_env()
        elif overnight_disabled_by_env():
            out["allow_overnight"] = False
        if out.get("allow_overnight") is False:
            prof = exits.ExitProfile.from_dict(out["exit_profile"])
            if prof.flatten == "none":
                out["exit_profile"] = _dc_replace(prof, flatten="session_close").to_dict()
        return out
    if out.get("horizon_mode") == "auto":
        sel = None
        if connection is not None and run_id and symbol:
            from . import strategy_selection
            sel = strategy_selection.current(None, run_id, symbol, connection=connection)
        eff_interval = interval or ((facts or {}).get("interval") if isinstance(facts, dict) else None)
        return _symbol_cfg(out, selection=sel, interval=eff_interval)
    return out


def _option_session_window(cfg, now):
    """(entry_cutoff, session_flatten_deadline) when options must flatten today, else None."""
    window = entry_deadline(cfg, now)
    if window is not None:
        return window
    if isinstance(cfg, dict) and cfg.get("allow_overnight") is False:
        now_utc = now.astimezone(UTC)
        bounds = trading_bounds(now_utc, "RTH")
        if not bounds:
            return now_utc, now_utc
        deadline = bounds[1] - SESSION_FLATTEN_LEAD
        return deadline - ENTRY_CUTOFF_LEAD, deadline
    return None


def _required_option_cutoff(cfg, expiry, now):
    """Earliest mandatory flatten cutoff for an option entry at ``now``."""
    window = _option_session_window(cfg, now)
    return option_strategy.earliest_option_cutoff(
        expiry, now=now, session_cutoff=window[1] if window else None,
        expiry_cutoff_mode=(cfg or {}).get("option_expiry_cutoff"),
    )


def _holds_overnight(profile):
    return profile.horizon == "swing" or profile.flatten == "none"


OVERNIGHT_REFUSAL = ("This exit profile holds positions overnight (swing horizon or no session flatten), and the "
                     "live engine stays flat at the close. Enable overnight holds on the run or set "
                     "INVEST_ALLOW_OVERNIGHT=1 (ensure INVEST_DISABLE_OVERNIGHT is not set).")


def _overnight_refusal(cfg):
    """OVERNIGHT_REFUSAL when the run's exit profile would hold overnight and overnight is not permitted, else None.
    Checked before any entry order is submitted (stock, Webull-routed and option entries); replay runs are exempt."""
    profile = _run_profile(cfg)
    return OVERNIGHT_REFUSAL if profile and _holds_overnight(profile) and not overnight_permitted(cfg) else None


# No new live entry inside this lead before the profile's flatten time: a position opened later would be flattened
# almost at once (a pure round trip of spread and slippage) or would leave the exit engine no time to manage it.
ENTRY_CUTOFF_LEAD = timedelta(minutes=5)


def entry_deadline(cfg, now):
    """(entry cutoff, flatten time) in UTC for a live run on ``now``'s trading day, or None when the run's exit
    profile may hold overnight (or the run has no profile). A flat-by-close profile flattens at the session close
    minus SESSION_FLATTEN_LEAD (15:55 ET), a zero_dte profile at 15:30 ET (or earlier on a half day); entries stop
    ENTRY_CUTOFF_LEAD before that. On a non-trading day both are ``now`` (no entry)."""
    profile = _run_profile(cfg)
    if not profile:
        return None
    flatten = "session_close" if _holds_overnight(profile) and not overnight_permitted(cfg) else profile.flatten
    if flatten not in ("session_close", "zero_dte"):
        return None
    now = now.astimezone(UTC)
    bounds = trading_bounds(now, "RTH")
    if not bounds:
        return now, now
    deadline = bounds[1] - SESSION_FLATTEN_LEAD
    if flatten == "zero_dte":
        deadline = min(deadline, exits.zero_dte_flatten_time(now).astimezone(UTC))
    return deadline - ENTRY_CUTOFF_LEAD, deadline


def _entry_time_refusal(cfg, now):
    """Why a live entry must not be opened at ``now`` (the profile's flatten time is too close or has passed), or
    None. Checked before any entry order on every live path (stock, routed, option, saved decisions); replay runs
    keep their own clock and are exempt."""
    window = entry_deadline(cfg, now)
    if window is None or now.astimezone(UTC) < window[0]:
        return None
    cutoff, deadline = window
    if cutoff == deadline:
        return "No new entries: the regular session is closed and this exit profile stays flat outside it."
    et = lambda moment: risk_rules.to_eastern(moment).strftime("%H:%M")
    return (f"No new entries from {et(cutoff)} ET: this exit profile flattens at {et(deadline)} ET, and an entry needs "
            f"at least {int(ENTRY_CUTOFF_LEAD.total_seconds() // 60)} minutes to be managed before then.")


def _requantify(exit_state, quantity):
    if not exit_state or quantity is None:
        return exit_state
    qty = float(quantity)
    return dict(exit_state, state=dict(exit_state["state"], quantity=qty, remaining_quantity=qty))


def _rebase_state(exit_state, fill):
    """Shift a provisional ExitState to the actual stock fill (ATR distances are kept)."""
    if not exit_state or fill is None:
        return exit_state
    state = exits.ExitState.from_dict(exit_state["state"])
    delta = float(fill) - state.entry_price
    if abs(delta) < 1e-9:
        return exit_state
    shift = lambda v: None if v is None else round(v + delta, 10)
    moved = _dc_replace(state, entry_price=float(fill), stop=max(0.01, shift(state.stop)), target=shift(state.target),
                        high_water=float(fill))
    return dict(exit_state, state=moved.to_dict())


def _snapshot(connection, snapshot_id):
    row = connection.execute("SELECT snapshot_json FROM decision_snapshots WHERE id=?", (snapshot_id,)).fetchone()
    return json.loads(row[0]) if row else None


def _record_routed_entry(db_path, run_id, job_id, *, gates=None):
    """After option_strategy.route: track a BUY ticket (local option fill or Webull paper submission)."""
    with transaction(db_path) as c:
        _reserve_routed_position(c, run_id, job_id, gates=gates)


def _reserve_routed_position(c, run_id, job_id, *, gates=None, observed_fill=False):
    """Store a protected position reservation in the same transaction as its routed ticket."""
    if not c.execute("SELECT 1 FROM automation_positions WHERE entry_job=?", (job_id,)).fetchone():
        cfg = _settings(c, run_id)
        if not cfg or not venues.exists(c, "tickets"):
            return
        run, job = _run(c, run_id), _job(c, run_id, job_id)
        ticket = c.execute("SELECT * FROM tickets WHERE job=?", (job_id,)).fetchone()
        if run["replay_start"] or not ticket or ticket["side"] != "BUY" or (
                ticket["status"] in TERMINAL_TICKET and not observed_fill):
            return
        snapshot = _snapshot(c, job["snapshot_id"])
        if not snapshot:
            return
        facts = snapshot["facts"]
        cfg = _entry_cfg(cfg, facts, connection=c, run_id=run_id, symbol=job["symbol"], interval=job["interval"])
        plan = facts.get("option_plan") or {}
        venue = "webull" if venues.linked(c, run["book"]) else "local"
        exit_state = None
        if plan.get("code") == ticket["code"] and plan.get("exit_plan"):
            instrument, exit_plan, sizing, gates = "option", plan["exit_plan"], plan.get("sizing", {}), plan.get("gates") or {}
        else:
            if ticket["code"] != job["symbol"]:
                return
            qty, entry = _stock_entry(snapshot, cfg, risk_level(c, run["book"]), gates=gates)
            if not qty:
                return
            instrument, exit_plan, sizing, gates = "stock", entry["plan"], entry["sizing"], entry["gates"]
            exit_state = _requantify(entry.get("exit_state"), ticket["qty"])
        filled = venue == "local" and ticket["status"] == "filled" and not observed_fill
        if venue == "webull":
            sizing = dict(sizing, entry_price_pending=True)
        if filled:
            exit_plan = _rebase(exit_plan, instrument, ticket["price"])
            exit_state = _rebase_state(exit_state, ticket["price"])
        _insert_position(c, run, job, code=ticket["code"], instrument=instrument, venue=venue, quantity=ticket["qty"],
                         entry_price=ticket["price"], plan=exit_plan, sizing=sizing, gates=gates, ref=ticket["id"],
                         opened_at=stamp(datetime.now(UTC)) if filled else None, exit_state=exit_state)
    return True


def reconcile_entry_fill(connection, order):
    """Track cumulative broker quantity even before its execution average is available."""
    if order.get("side") != "BUY":
        return
    ref = order.get("ref")
    row = connection.execute("SELECT * FROM automation_positions WHERE entry_ref=? AND venue='webull'",
                             (ref,)).fetchone()
    reported = risk_rules._num(order.get("filled_qty"))
    if not row:
        return
    ticket = connection.execute("SELECT qty FROM tickets WHERE id=?", (ref,)).fetchone()
    if not ticket:
        return
    if reported is None and order.get("status") == "filled":
        reported = ticket["qty"]
    if reported is None or reported < 1:
        return
    filled = min(ticket["qty"], int(reported))
    sizing = json.loads(row["sizing"])
    status = row["status"]
    unopened = status in ("pending", "cancelled", "closed")
    held = 0 if unopened else row["quantity"]
    prior = sizing.get("entry_filled_qty", held)
    if filled < prior:
        return
    average = risk_rules._dec(order.get("price"))
    if average is not None and average <= 0:
        average = None
    previous_average = risk_rules._dec(sizing.get("entry_reported_average"))
    more = filled - prior
    if not more and (average is None or (average == previous_average and not sizing.get("entry_price_pending"))):
        return
    quantity = held + more
    if not quantity:
        return
    basis = None
    if average is not None:
        disposed = risk_rules._dec(sizing.get("entry_disposed_basis"))
        if held == prior:
            basis = average
        elif disposed is not None:
            adjusted = (average * filled - disposed) / quantity
            if adjusted > 0:
                basis = adjusted
        sizing["entry_reported_average"] = str(average)
    sizing.update(entry_filled_qty=filled, entry_price_pending=basis is None)
    if unopened:
        sizing.pop("exit_dispatch_ref", None)
        sizing.pop("exit_fill", None)
    changes = {"quantity": quantity, "sizing": json.dumps(sizing)}
    if unopened:
        changes.update(status="open", opened_at=(order.get("filled_at") or stamp(datetime.now(UTC)))
                       if status == "closed" else row["opened_at"] or order.get("filled_at") or stamp(datetime.now(UTC)),
                       closed_at=None, exit_order=None, exit_ref=None, exit_at=None, exit_attempts=0,
                       exit_price=None, last_bar=None)
    if basis is not None:
        original = _plan_of(row)
        plan = _rebase(original.to_dict(), row["instrument"], basis)
        if not unopened:
            plan = _dc_replace(plan, stop_loss=max(plan.stop_loss, original.stop_loss))
        water = float(basis) if unopened else max(float(basis), row["high_water"] or float(basis))
        changes.update(entry_price=str(basis), exit_plan=json.dumps(plan.to_dict()),
                       high_water=water)
    if row["exit_state"]:
        data = json.loads(row["exit_state"])
        state = exits.ExitState.from_dict(data["state"])
        protected_qty = quantity if unopened else state.quantity + more
        if basis is not None:
            rebased = exits.ExitState.from_dict(_rebase_state(dict(data, state=state.to_dict()), basis)["state"])
            state = rebased if unopened else _dc_replace(rebased, stop=max(state.stop, rebased.stop),
                                                          high_water=max(state.high_water, rebased.high_water))
        if status == "closed":
            # A late BUY starts fresh exposure. Only a still-open position keeps its ratcheted stop.
            stop = max(0.01, round(state.entry_price - state.initial_risk_per_unit, 10))
            state = _dc_replace(state, stop=stop, stop_reason="stop_loss", high_water=state.entry_price,
                                bars_held=0, scaled_levels_done=0, breakeven_done=False)
        state = _dc_replace(state, quantity=float(protected_qty), remaining_quantity=float(quantity))
        changes["exit_state"] = json.dumps(dict(data, state=state.to_dict(),
                                                 pending=None if unopened else data.get("pending"),
                                                 scale_out_partial=0 if status == "closed" else int(data.get("scale_out_partial") or 0)))
    if basis is None:
        changes["note"] = "Webull reported filled quantity; execution cost is incomplete. Frozen protection remains active."
    elif json.loads(row["sizing"]).get("entry_price_pending"):
        changes["note"] = "Webull reported the execution average. Protection remains active."
    _update(connection, row["id"], status, **changes)


# --- Tier 1 exit engine -----------------------------------------------------

TERMINAL_TICKET = ("cancelled", "canceled", "rejected", "expired", "failed")
OPTION_POLL_SECONDS = 5.0
EXIT_RETRY_SECONDS = 10.0
MAX_EXIT_ATTEMPTS = 10
ERROR_RETRY_SECONDS = 300.0       # an error position (exit failed MAX_EXIT_ATTEMPTS times) is retried this often
EXIT_QUOTE_MAX_AGE_MS = 60_000   # older option quotes never move stops, targets, trails or the high-water mark
FORCED_EXITS = ("time_cutoff", "zero_dte_flatten")
# Stock exits that act on time alone and may route while the last print is stale (price exits may not).
STOCK_TIME_EXITS = FORCED_EXITS + ("session_flatten", "event_flatten", "max_hold", "signal_reversal",
                                   "regime_exit")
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
        quantity = row["quantity"]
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
            terminal = ticket and ticket["status"] in ("filled", *TERMINAL_TICKET)
            if row["venue"] == "webull":
                link = venues.linked(c, row["book"])
                orders = json.loads(link["snapshot"]).get("broker_orders", []) if link else []
                broker_order = next((order for order in orders if order["ref"] == row["entry_ref"]
                                     and order["side"] == "BUY"), {})
                reconcile_entry_fill(c, broker_order)
                if c.execute("SELECT status FROM automation_positions WHERE id=?", (row["id"],)).fetchone()[0] == "open":
                    return "open"
                if terminal and ticket["status"] == "filled":
                    return None  # A Webull ticket stores the requested limit, never use it as a fill.
            if not fill and ticket and ticket["status"] == "filled":
                fill = (ticket["price"], stamp(now))
            elif not fill and (not ticket or terminal):
                _update(c, row["id"], "pending", status="cancelled", closed_at=stamp(now),
                        note="Entry ticket " + (ticket["status"] if ticket else "missing") + ".")
                return "cancelled"
        if not fill:
            return None
        plan = _rebase(json.loads(row["exit_plan"]), row["instrument"], fill[0])
        extra = {}
        if row.get("exit_state"):
            state = _requantify(json.loads(row["exit_state"]), quantity)
            extra["exit_state"] = json.dumps(_rebase_state(state, fill[0]))
        _update(c, row["id"], "pending", status="open", quantity=quantity,
                entry_price=str(fill[0]), exit_plan=json.dumps(plan.to_dict()),
                high_water=float(fill[0]), opened_at=fill[1], **extra)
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


def reconcile_exit_fill(connection, order):
    """Keep the largest cumulative SELL report until the exit engine settles its ticket."""
    if order.get("side") != "SELL" or not order.get("ref"):
        return
    row = connection.execute(
        """SELECT id, sizing FROM automation_positions WHERE venue='webull' AND status='exiting'
           AND book=(SELECT book FROM tickets WHERE id=?) AND exit_ref=?""", (order["ref"], order["ref"])).fetchone()
    filled = risk_rules._num(order.get("filled_qty"))
    if not row or filled is None or filled < 1:
        return
    sizing = json.loads(row["sizing"])
    prior = sizing.get("exit_fill") or {}
    if prior.get("ref") != order["ref"] or filled > prior["quantity"]:
        sizing["exit_fill"] = dict(ref=order["ref"], quantity=int(filled), price=order.get("price"))
        _update(connection, row["id"], "exiting", sizing=json.dumps(sizing))


def _settle_exit(db_path, row, now, *, expected_ref=None):
    """exiting -> closed when the SELL filled; back to open (retry) or error when it failed."""
    with transaction(db_path) as c:
        stored = c.execute("SELECT * FROM automation_positions WHERE id=? AND status='exiting'",
                           (row["id"],)).fetchone()
        if not stored:
            return None
        if expected_ref is not None and stored["exit_ref"] != expected_ref:
            return None
        row = dict(stored)
        status, price, reason, sold = None, None, None, 0
        if row["exit_order"] is not None:
            order = c.execute("""SELECT o.status, o.reason, o.quantity, f.price FROM paper_orders o
                                 LEFT JOIN paper_fills f ON f.order_id=o.id WHERE o.id=?""",
                              (row["exit_order"],)).fetchone()
            status, price, reason = (order["status"], order["price"], order["reason"]) if order else ("rejected", None, None)
            sold = order["quantity"] or 0 if order else 0
        elif row["exit_ref"]:
            ticket = c.execute("SELECT status, price, qty FROM tickets WHERE id=?", (row["exit_ref"],)).fetchone()
            status = ticket["status"] if ticket else "rejected"
            price = ticket["price"] if ticket else None
            sold = ticket["qty"] if ticket and status == "filled" else 0
            if ticket and row["venue"] == "webull" and status in ("filled", *TERMINAL_TICKET):
                link = venues.linked(c, row["book"])
                snapshot = json.loads(link["snapshot"]) if link else {}
                for order in snapshot.get("broker_orders", ()):
                    if order["ref"] == row["exit_ref"]:
                        reconcile_exit_fill(c, order)
                sizing = json.loads(c.execute(
                    "SELECT sizing FROM automation_positions WHERE id=?", (row["id"],)).fetchone()[0])
                report = sizing.get("exit_fill") or {}
                if report.get("ref") == row["exit_ref"]:
                    if status != "filled":
                        sold = min(ticket["qty"], report["quantity"])
                    price = report["price"] or price
            if status in TERMINAL_TICKET:
                status = "filled" if sold else "rejected"
        else:
            return None
        if status == "filled":
            sizing = json.loads(row["sizing"])
            if sold and price is not None and not sizing.get("entry_price_pending"):
                from . import standing
                standing.record_exit(connection=c, row=row, price=price, sold=sold, now=now)
            if sold and row["venue"] == "webull":
                # Read the updated sizing after reconcile_exit_fill added the broker's sale report.
                sizing = json.loads(c.execute("SELECT sizing FROM automation_positions WHERE id=?",
                                             (row["id"],)).fetchone()[0])
                total = sizing.get("entry_filled_qty", row["quantity"])
                disposed = (risk_rules._dec(sizing.get("entry_disposed_basis"))
                            if total != row["quantity"] else Decimal(0))
                if disposed is not None and not sizing.get("entry_price_pending"):
                    disposed += Decimal(row["entry_price"]) * min(sold, row["quantity"])
                else:
                    disposed = None
                sizing.update(entry_filled_qty=total, entry_disposed_basis=None if disposed is None else str(disposed))
                _update(c, row["id"], "exiting", sizing=json.dumps(sizing))
            held = _held(c, row)
            data = json.loads(row["exit_state"]) if row.get("exit_state") else None
            if data and data.get("pending"):
                return _settle_reduce(c, row, data, held, price, now, sold)
            remaining = max(0, row["quantity"] - sold)
            if held is not None:
                remaining = min(held, remaining)
            if remaining:
                extra = {}
                if data:
                    state = _dc_replace(exits.ExitState.from_dict(data["state"]), remaining_quantity=float(remaining))
                    extra["exit_state"] = json.dumps(dict(data, state=state.to_dict(), pending=None))
                _update(c, row["id"], "exiting", status="open", quantity=remaining, exit_order=None, exit_ref=None,
                        note=f"Exited part at {price}; {remaining} remain.", **extra)
                _clear_exit_dispatch(c, row["id"])
                return "partial"
            _update(c, row["id"], "exiting", status="closed", exit_price=None if price is None else str(price),
                    closed_at=stamp(now))
            _clear_exit_dispatch(c, row["id"])
            return "closed"
        if status == "rejected":
            _exit_failed(c, row["id"], row["exit_attempts"], reason or "Exit order was rejected.")
            return "failed"
    return None


def _exit_failed(c, position_id, attempts, reason):
    final = attempts >= MAX_EXIT_ATTEMPTS
    retry = f"Exit failed; manual action required (the exit engine retries every {int(ERROR_RETRY_SECONDS // 60)} " \
        "minutes): "
    _update(c, position_id, "exiting", status="error" if final else "open", exit_order=None, exit_ref=None,
            note=(retry if final else "Exit retry pending: ") + str(reason)[:300])
    _clear_exit_dispatch(c, position_id)
    # A failed scale-out leaves its level unbooked; a later bar touching the level may retry it.
    c.execute("UPDATE automation_positions SET exit_state=json_set(exit_state, '$.pending', json('null')) "
              "WHERE id=? AND exit_state IS NOT NULL", (position_id,))


def _settle_reduce(c, row, data, held, price, now, sold):
    """A filled scale-out SELL: book the levels and keep managing the exact remainder (never negative)."""
    pending = data["pending"]
    remaining = int(row["quantity"]) - sold
    if held is not None:
        remaining = min(remaining, held)
    remaining = max(remaining, 0)
    state = exits.ExitState.from_dict(data["state"])
    completed = sold >= pending["quantity"]
    state = _dc_replace(state, remaining_quantity=float(remaining),
                        scaled_levels_done=state.scaled_levels_done + (int(pending.get("levels") or 1)
                                                                      if completed else 0))
    prior_partial = int(data.get("scale_out_partial") or 0)
    next_partial = 0 if completed else prior_partial + sold
    data = dict(data, state=state.to_dict(), pending=None, scale_out_partial=next_partial)
    if remaining == 0:
        _update(c, row["id"], "exiting", status="closed", quantity=0, exit_state=json.dumps(data),
                exit_price=None if price is None else str(price), closed_at=stamp(now))
        _clear_exit_dispatch(c, row["id"])
        return "closed"
    _update(c, row["id"], "exiting", status="open", quantity=remaining, exit_order=None, exit_ref=None, exit_at=None,
            exit_state=json.dumps(data), note=f"Scaled out {sold} at {price}; {remaining} remain.")
    _clear_exit_dispatch(c, row["id"])
    return "partial"


def _plan_of(row):
    return risk_rules.ExitPlan.from_dict(json.loads(row["exit_plan"]))


_BAR_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _completed_bars(reader, symbol, lower, now):
    """Completed one-minute trade bars starting in [lower, now) built from prints received by ``now``, oldest first,
    each as (candle, late) where ``late`` is True when any print of the bar reached us more than
    EXIT_QUOTE_MAX_AGE_MS after its market time (a late-delivered print). Bounded: one indexed range read on
    observations(ticker, source_time_ms) from the position's last processed bar, never the symbol's whole history.
    Same rows and revision rule as paper._live_candles (candles.load_observed_minutes)."""
    now = now.astimezone(UTC)
    lower = lower.astimezone(UTC).replace(second=0, microsecond=0)
    latest_closed = now.replace(second=0, microsecond=0)
    if latest_closed <= lower:
        return []
    cutoff = stamp(now)
    rows = reader.execute(
        """SELECT o.source_time_ms, o.received_at_utc, o.source_message_json ->> '$.price' FROM observations AS o
           WHERE o.ticker = ? AND o.source_time_ms >= ? AND o.source_time_ms < ? AND o.source = ?
             AND o.received_at_utc <= ?
             AND NOT EXISTS (
                 SELECT 1 FROM observations AS r
                 WHERE o.source_event_id IS NOT NULL AND r.source = o.source AND r.ticker = o.ticker
                   AND r.source_event_id = o.source_event_id AND r.revision_of_id = o.id AND r.received_at_utc <= ?)
           ORDER BY o.source_time_ms, o.received_at_utc, o.id""",
        (symbol, int(lower.timestamp() * 1000), int(latest_closed.timestamp() * 1000), OBSERVATION_SOURCE,
         cutoff, cutoff))
    bars = []
    for minute, group in _groupby(rows, key=lambda r: r[0] // 60_000):
        prices, late = [], False
        for source_ms, received, price in group:
            try:
                value = float(price)
            except (TypeError, ValueError):
                continue
            prices.append(value)
            late = late or datetime.fromisoformat(received).timestamp() * 1000 - source_ms > EXIT_QUOTE_MAX_AGE_MS
        if prices:
            start = datetime.fromtimestamp(minute * 60, UTC)
            bars.append(({"timestamp": start.strftime(_BAR_FORMAT), "open": prices[0], "high": max(prices),
                          "low": min(prices), "close": prices[-1], "volume": None}, late))
    return bars


def _fresh_trade(reader, row, now, opened):
    """The latest trade print when it may drive price-based exits (stamped after the entry and at most
    EXIT_QUOTE_MAX_AGE_MS old at ``now``), else None. Stale or late-delivered prints never trigger a stop, target,
    trail or scale-out; only time, session, 0DTE and event flattens act without a fresh print."""
    trade = _last_trade(reader, row["code"])
    if not trade or trade["price"] is None or trade["source_time_ms"] < int(opened.timestamp() * 1000):
        return None
    return trade if abs(now.timestamp() * 1000 - trade["source_time_ms"]) <= EXIT_QUOTE_MAX_AGE_MS else None


def _new_bars(db_path, row, now, opened, last_bar):
    """(fresh trade or None, new completed bars after ``last_bar`` as (candle, late)). Bars delivered on time are
    always evaluated, including bars that closed while the engine was down or the position was exiting (catch-up);
    a bar holding a late-delivered print (``late``) must never drive a price exit. Bounded per pass: the read starts
    at the position's last processed bar."""
    first = opened.replace(second=0, microsecond=0) + timedelta(minutes=1)
    latest_closed = now.replace(second=0, microsecond=0) - timedelta(minutes=1)
    with _reader(db_path) as reader:
        trade = _fresh_trade(reader, row, now, opened)
        if latest_closed < first or (last_bar and latest_closed.strftime(_BAR_FORMAT) <= last_bar):
            return trade, []
        lower = max(first, datetime.strptime(last_bar, _BAR_FORMAT).replace(tzinfo=UTC) + timedelta(minutes=1)) \
            if last_bar else first
        return trade, _completed_bars(reader, row["code"], lower, now)


def _option_timing(reader, row, plan):
    """Read the frozen hold budget, with a time-only safety envelope for pre-fix scalp positions."""
    if plan.premium_atr is not None:
        return plan.time_cutoff, plan.max_hold_seconds
    from .standing import position_settings
    cfg = position_settings(reader, row) or _settings(reader, row["run"])
    profile = _run_profile(cfg)
    if not profile or profile.horizon != "scalp":
        return plan.time_cutoff, None
    run = _run(reader, row["run"])
    entry = datetime.fromisoformat(row["created_at"])
    bounds = trading_bounds(entry, "RTH")
    window = entry_deadline(cfg, max(entry, bounds[0]) if bounds else entry)
    deadline = min(plan.time_cutoff, window[1]) if plan.time_cutoff and window else (
        window[1] if window else plan.time_cutoff)
    interval = INTERVAL_MINUTES.get((cfg or {}).get("interval") or run["interval"])
    seconds = 60 * interval * profile.max_hold_bars if interval and profile.max_hold_bars else None
    return deadline, seconds


def _evaluate(db_path, row, now, quotes):
    """Run risk.evaluate_exit over new completed bars and the latest quote. Returns (decision, high_water, last_bar)."""
    plan = _plan_of(row)
    water, last_bar = row["high_water"], row["last_bar"]
    expiry = option_chain.contract(row["code"])["expiry"] if row["instrument"] == "option" else None
    if expiry and now >= risk_rules.flatten_time(expiry):
        return risk_rules.ExitDecision("exit", "zero_dte_flatten", None, water, plan.stop_loss), water, last_bar
    if row["exit_reason"] == "signal_reversal":
        return risk_rules.ExitDecision("exit", "signal_reversal", None, water, plan.stop_loss), water, last_bar
    if row["instrument"] == "option":
        with _reader(db_path) as reader:
            cutoff, hold = _option_timing(reader, row, plan)
        if cutoff and now >= cutoff:
            reason = "session_flatten" if plan.premium_atr is not None or cutoff != plan.time_cutoff else "time_cutoff"
            return risk_rules.ExitDecision("exit", reason, None, water, plan.stop_loss), water, last_bar
        if hold and now >= datetime.fromisoformat(row["opened_at"]) + timedelta(seconds=hold):
            return risk_rules.ExitDecision("exit", "max_hold", None, water, plan.stop_loss), water, last_bar
        if plan.flatten_on_event and exits.event_state(now, row["symbol"], _event_calendar()) == "flatten":
            return risk_rules.ExitDecision("exit", "event_flatten", None, water, plan.stop_loss), water, last_bar
        q = quotes.get(row["code"])
        if _live_option_quote(q, now):
            bar = {"bid": q.get("bid"), "ask": q.get("ask"), "last": q.get("last") or q.get("price"),
                   "quote_time_ms": q.get("quote_time_ms") or q.get("time")}
            decision = option_strategy.exit_check(plan, bar, now=now, high_water=water)
            return risk_rules.ExitDecision(**decision), decision["high_water"], last_bar
        return None, water, last_bar
    opened = datetime.fromisoformat(row["opened_at"])
    trade, bars = _new_bars(db_path, row, now, opened, last_bar)
    for candle, late in bars:
        last_bar = candle["timestamp"]
        if late:
            continue        # a late-delivered print never moves the high-water mark or triggers an exit
        result = risk_rules.evaluate_exit(plan, candle, high_water=water)
        water = result.high_water
        if result.action == "exit":
            return result, water, last_bar
    if trade is not None:
        result = risk_rules.evaluate_exit(plan, {"last": trade["price"], "time": trade["source_time_ms"]},
                                          now=now, high_water=water)
        return result, result.high_water, last_bar
    # No fresh print: stale prices never trigger price exits; the plan's time cutoff still applies.
    if plan.time_cutoff is not None and now >= plan.time_cutoff:
        reason = "zero_dte_flatten" if plan.zero_dte else "time_cutoff"
        return risk_rules.ExitDecision("exit", reason, None, water, plan.stop_loss), water, last_bar
    return None, water, last_bar


SESSION_FLATTEN_LEAD = risk_rules.SESSION_FLATTEN_LEAD
_calendar_cache = {}


def _event_calendar():
    """Event calendar from INVEST_EVENT_CALENDAR (local JSON, cached by path and mtime). Empty by default; a
    malformed file is logged and treated as empty."""
    path = os.environ.get(exits.EVENT_CALENDAR_ENV, "").strip()
    if not path:
        return []
    try:
        key = (path, os.stat(path).st_mtime_ns)
        if key not in _calendar_cache:
            _calendar_cache.clear()
            _calendar_cache[key] = exits.load_event_calendar(environ={exits.EVENT_CALENDAR_ENV: path})
        return _calendar_cache[key]
    except (OSError, ValueError, KeyError, TypeError):
        import logging
        logging.getLogger(__name__).warning("Event calendar %s could not be read; using none.", path)
        return []


def _session_flatten_time(moment):
    """Live session-flatten time (regular close minus SESSION_FLATTEN_LEAD) for ``moment``'s trading day, or
    None before that day's open or on a non-trading day."""
    bounds = trading_bounds(moment.astimezone(UTC), "RTH")
    if not bounds or moment.astimezone(UTC) < bounds[0]:
        return None
    return bounds[1] - SESSION_FLATTEN_LEAD


def _profile_context(reader, row, data, now):
    """ExitContext inputs read from Tier 2 / signal state: signal flip after entry, regime, event state."""
    record = None
    if venues.exists(reader, "automation_signals"):
        found = reader.execute("SELECT signal_json FROM automation_signals WHERE run=? AND symbol=?",
                               (row["run"], row["symbol"])).fetchone()
        record = json.loads(found[0]) if found else None
    record = record or {}
    after_entry = not record.get("reseeded") and str(record.get("candle") or "") > str(data.get("entry_candle") or "")
    entry = row["entry_strategy"] if "entry_strategy" in row.keys() else None
    if entry and "variant_states" in record:
        from .strategy_selection import variant_key
        params = json.loads(row["entry_params"]) if row["entry_params"] else None
        rec_interval = str(record.get("interval") or "")
        name_key, ser_key = variant_key(entry, params)
        variant = _variant_state_key(rec_interval, name_key, ser_key)
        legacy_variant = json.dumps((name_key, ser_key), separators=(",", ":"))
        state_val = record["variant_states"].get(variant)
        if state_val is None and not rec_interval:
            state_val = record["variant_states"].get(legacy_variant)
        regime_val = (record.get("variant_regimes") or {}).get(variant)
        if regime_val is None and not rec_interval:
            regime_val = (record.get("variant_regimes") or {}).get(legacy_variant)
        same_interval = not data.get("interval") or not rec_interval or str(data.get("interval")) == rec_interval
        flipped = after_entry and same_interval and state_val == -1
        regime = regime_val if (after_entry and same_interval) else None
    elif entry and isinstance(record.get("states"), dict):
        # Auto-selected runs: the position's own entry strategy decides a signal reversal, not the active set.
        flipped = after_entry and record["states"].get(entry) == -1
        regime = (record.get("regimes") or {}).get(entry) if after_entry else None
    else:
        flipped = after_entry and record.get("signal") == -1
        regime = record.get("regime") if after_entry else None
    regime_ok = False if regime == "range" else True if regime == "trend" else None
    event = exits.event_state(now, row["symbol"], _event_calendar(), bool(record.get("news_material")))
    return {"atr": data.get("atr"), "signal_flipped": flipped, "regime_ok": regime_ok, "event": event,
            "cost_allowance_per_unit": data.get("cost_allowance") or 0.0}


def _live_profile(data):
    """The stored profile adapted to 1-minute evaluation: max hold in run bars becomes minutes, and a profile
    that would hold overnight is flattened at the session close unless overnight is permitted for this position."""
    profile = exits.ExitProfile.from_dict(data["profile"])
    minutes = INTERVAL_MINUTES.get(data.get("interval") or "1m", 1)
    changes = {}
    if profile.max_hold_bars is not None and minutes > 1:
        changes["max_hold_bars"] = profile.max_hold_bars * minutes
    if _holds_overnight(profile) and not overnight_permitted(data):
        changes["flatten"] = "session_close"
    return _dc_replace(profile, **changes) if changes else profile


def _first_exit(actions):
    """(exit action or None, [reduce actions]) from one exits.evaluate result."""
    exit_action = next((a for a in actions if a.kind == "exit"), None)
    return exit_action, ([] if exit_action else [a for a in actions if a.kind == "reduce"])


def _evaluate_profile(db_path, row, now):
    """Exit-profile evaluation for a managed stock position over new completed 1m bars, then the latest fresh
    trade. Stops, break-even, trail and scale-out prices are absolute, so 1m bars resolve the run-interval rule
    more finely. Returns (decision or None, high_water, last_bar, exit_state JSON, (reduce qty, levels) or None).
    """
    data = json.loads(row["exit_state"])
    profile = _live_profile(data)
    state = _dc_replace(exits.ExitState.from_dict(data["state"]), remaining_quantity=float(row["quantity"]))
    water, last_bar = row["high_water"], row["last_bar"]
    with _reader(db_path) as reader:
        base = _profile_context(reader, row, data, now)

    def decide(action, reduces):
        nonlocal state
        if action is not None:
            decision = risk_rules.ExitDecision("exit", action.reason, action.price, state.high_water, state.stop)
            return decision, None
        target_qty = sum(int(a.quantity) for a in reduces)
        prior_partial = int(data.get("scale_out_partial") or 0)
        qty = min(max(0, target_qty - prior_partial), int(state.remaining_quantity))
        if qty == 0:
            state = _dc_replace(state, scaled_levels_done=state.scaled_levels_done + len(reduces))
            data["scale_out_partial"] = 0
            return None, None
        decision = risk_rules.ExitDecision("reduce", "scale_out", reduces[0].price, state.high_water, state.stop)
        return decision, (qty, len(reduces))

    def result(decision=None, reduce=None):
        return (decision, state.high_water, last_bar, json.dumps(dict(data, state=state.to_dict())), reduce)

    opened = datetime.fromisoformat(row["opened_at"])
    trade, bars = _new_bars(db_path, row, now, opened, last_bar)
    for candle, late in bars:
        if late:
            # A bar holding a late-delivered print is consumed without acting on its prices (no stop move, no
            # price exit); it still counts toward max hold.
            state = _dc_replace(state, bars_held=state.bars_held + 1)
            last_bar = candle["timestamp"]
            continue
        end = datetime.fromisoformat(candle["timestamp"].replace("Z", "+00:00")) + timedelta(minutes=1)
        ctx = dict(base, now=end, session_close=_session_flatten_time(end - timedelta(seconds=1)))
        actions = exits.evaluate(profile, state, candle, ctx)
        action, reduces = _first_exit(actions)
        # Stop moves apply for the next bar; quantities change only when the routed SELL fills.
        state = exits.apply_actions(profile, state, candle, [a for a in actions if a.kind == "move_stop"])
        last_bar = candle["timestamp"]
        if action is None and reduces and not sum(a.quantity for a in reduces):
            # Levels too small to sell a whole share are booked without an order.
            state = _dc_replace(state, scaled_levels_done=state.scaled_levels_done + len(reduces))
            continue
        if action is not None or reduces:
            decision, reduce = decide(action, reduces)
            if decision is not None:
                return result(decision, reduce)
            continue
    # Between bars: the latest fresh trade can trigger stops, targets, scale-outs and state exits, and the session
    # flatten fires on time alone. Ticks never move stops or count toward max hold.
    tick_profile = _dc_replace(profile, max_hold_bars=None)
    ctx = dict(base, now=now, session_close=_session_flatten_time(now))
    if risk_rules.to_eastern(opened).date() < risk_rules.to_eastern(now).date():
        ctx["session_close"] = now          # carried past a session close: flatten unless the profile holds overnight
    if trade is not None:
        actions = exits.evaluate(tick_profile, state, {"close": float(trade["price"])}, ctx)
        action, reduces = _first_exit(actions)
        if action is not None or sum(a.quantity for a in reduces):
            decision, reduce = decide(action, reduces)
            return result(decision, reduce)
        return result()
    # No fresh trade: stale prices never trigger price exits, but time and event flattens still apply (the
    # mandatory 15:30 ET zero-DTE flatten first, as in exits._close_reason).
    if profile.flatten == "zero_dte" and now >= exits.zero_dte_flatten_time(now):
        return result(risk_rules.ExitDecision("exit", "zero_dte_flatten", None, state.high_water, state.stop))
    if profile.flatten != "none" and ctx["session_close"] is not None and now >= ctx["session_close"]:
        return result(risk_rules.ExitDecision("exit", "session_flatten", None, state.high_water, state.stop))
    if ctx["event"] == "flatten" and profile.event_exit == "flatten":
        return result(risk_rules.ExitDecision("exit", "event_flatten", None, state.high_water, state.stop))
    return result()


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
    age = (now or datetime.now(UTC)).timestamp() * 1000 - trade["source_time_ms"]
    if reason not in STOCK_TIME_EXITS and abs(age) > EXIT_QUOTE_MAX_AGE_MS:
        return None   # a price-based exit never sends a limit priced off a stale last print
    # Marketable sell limit for the Webull paper venue.
    return (Decimal(str(trade["price"])) * Decimal("0.995")).quantize(Decimal(".01"), rounding="ROUND_DOWN")


def _recover_preparing_tickets(c):
    """Release Webull tickets that crashed before orders/place was entered; unconfirmed tickets stay fenced."""
    if not venues.exists(c, "tickets"):
        return
    now_iso = stamp(datetime.now(UTC))
    for ticket in c.execute("SELECT id, side FROM tickets WHERE status='preparing'").fetchall():
        c.execute("UPDATE tickets SET status='cancelled' WHERE id=? AND status='preparing'", (ticket["id"],))
        if not venues.exists(c, "automation_positions"):
            continue
        if ticket["side"] == "SELL":
            for pos in c.execute(
                """SELECT id, exit_attempts FROM automation_positions WHERE status='exiting'
                   AND (exit_ref=? OR (exit_ref IS NULL AND json_extract(sizing,'$.exit_dispatch_ref')=?))""",
                (ticket["id"], ticket["id"]),
            ).fetchall():
                _exit_failed(c, pos["id"], pos["exit_attempts"], "Restarted before Webull order dispatch.")
        elif ticket["side"] == "BUY":
            for pos in c.execute(
                "SELECT id FROM automation_positions WHERE status='pending' AND entry_ref=?",
                (ticket["id"],),
            ).fetchall():
                _update(c, pos["id"], "pending", status="cancelled", closed_at=now_iso,
                        note="Restarted before Webull entry dispatch.")


def _recover_unlinked_exits(c):
    """At startup the exit loop is stopped, so absent durable dispatch evidence can be resolved safely."""
    for row in c.execute("""SELECT * FROM automation_positions
                            WHERE status='exiting' AND exit_ref IS NULL AND exit_order IS NULL""").fetchall():
        if row["note"] and row["note"].startswith("Deterministic scanner exit: Webull route "):
            continue  # Preserve the scanner's separate exact ownership recovery.
        ref = json.loads(row["sizing"]).get("exit_dispatch_ref")
        job = None
        if not ref and row["exit_reason"] == "signal_reversal" and row["note"]:
            _, separator, suffix = row["note"].rpartition(": Webull route ")
            if separator and suffix.endswith("."):
                job = c.execute("""SELECT id FROM paper_automation_jobs WHERE id=? AND run_id=? AND book=?
                    AND symbol=?""", (suffix[:-1], row["run"], row["book"], row["symbol"])).fetchone()
        if ref or job:
            ticket = c.execute("""SELECT id FROM tickets WHERE (id=? OR job=?) AND book=? AND code=?
                AND side='SELL'""", (ref, job[0] if job else None, row["book"], row["code"])).fetchone()
            if ticket:
                _update(c, row["id"], "exiting", exit_ref=ticket[0], note="Recovered the durable exit ticket.")
                continue
        else:
            possible_local_fill = row["instrument"] == "option" and c.execute(
                """SELECT 1 FROM tickets WHERE book=? AND code=? AND side='SELL' AND status='filled'
                   AND (? IS NULL OR submitted>=?) LIMIT 1""",
                (row["book"], row["code"], row["exit_at"], row["exit_at"]),
            ).fetchone()
            if row["venue"] == "webull" or possible_local_fill:
                # Old claims cannot prove ownership of a matching fill or the absence of a remote dispatch.
                _update(c, row["id"], "exiting", note="Exit dispatch is ambiguous after restart; reconcile paper orders.")
                continue
        _exit_failed(c, row["id"], row["exit_attempts"], "Restarted before a durable exit submission.")


def _route_exit(db_path, row, decision, quotes, submit, now, quantity=None, levels=0, *, job_id=None):
    """Claim the position (open -> exiting) and route exactly one SELL for the held quantity, or for
    ``quantity`` units when this is a scale-out (recorded as the position's pending reduce)."""
    note = f"{decision.reason} at {decision.price}" if decision.price is not None else str(decision.reason)
    ref = uuid4().hex
    with transaction(db_path) as c:
        claimed = c.execute(
            """UPDATE automation_positions SET status='exiting', exit_reason=?, exit_at=?, note=?,
               exit_attempts=exit_attempts+1 WHERE id=? AND status='open' AND exit_attempts=?
               AND quantity=? AND exit_plan=? AND exit_state IS ? RETURNING exit_attempts""",
            (decision.reason, stamp(now), note, row["id"], row["exit_attempts"],
             row["quantity"], row["exit_plan"], row.get("exit_state"))).fetchone()
        if not claimed:
            return None
        attempts = claimed[0]
        row = dict(c.execute("SELECT * FROM automation_positions WHERE id=?", (row["id"],)).fetchone())
        held = _held(c, row)
        qty = row["quantity"] if held is None else min(row["quantity"], held)
        if decision.reason == "signal_reversal" and quantity is not None:
            qty = min(qty, quantity)
        if row.get("exit_state"):
            data = json.loads(row["exit_state"])
            reduce = quantity is not None and 0 < int(quantity) < qty
            if quantity is not None and int(quantity) <= 0:
                raise ValueError("A scale-out needs a positive quantity.")
            if reduce:
                qty = int(quantity)
            data["pending"] = {"quantity": qty, "levels": levels} if reduce else None
            c.execute("UPDATE automation_positions SET exit_state=? WHERE id=?", (json.dumps(data), row["id"]))
            row = dict(row, exit_state=json.dumps(data))
        if qty <= 0:
            _update(c, row["id"], "exiting", status="closed", closed_at=stamp(now),
                    note="Nothing left to sell when the exit triggered.")
            _clear_exit_dispatch(c, row["id"])
            return "closed"
        if row["instrument"] == "stock" and row["venue"] == "local":
            order = submit_order(c, row["book"], row["code"], "sell", f"exit-{row['id']}-{attempts}", qty, None)
            if order["status"] == "pending":
                _update(c, row["id"], "exiting", exit_order=order["id"])
                if job_id:
                    c.execute("""UPDATE paper_automation_jobs SET order_id=?,status='pending'
                                 WHERE id=? AND run_id=? AND status='signal_exit'""",
                              (order["id"], job_id, row["run"]))
                return "submitted"
            _exit_failed(c, row["id"], attempts, order["reason"])
            return "failed"
        c.execute("UPDATE automation_positions SET sizing=json_set(sizing,'$.exit_dispatch_ref',?) WHERE id=?",
                  (ref, row["id"]))
    try:
        limit = _exit_price(db_path, row, quotes, decision.reason, now)
        if limit is None or limit <= 0:
            raise ValueError("No executable exit price.")
        kwargs = {"protective": True, "position_id": row["id"]} if submit is venues.submit else {}
        status, reason = submit(db_path, row["book"], row["code"], row["instrument"] == "option", "SELL", qty, limit,
                                ref, **kwargs)
    except Exception as exc:
        with transaction(db_path) as c:
            ticket = c.execute("SELECT status FROM tickets WHERE id=?", (ref,)).fetchone()
            if ticket and ticket["status"] != "preparing":
                c.execute("""UPDATE automation_positions SET exit_ref=?, note=? WHERE id=? AND status='exiting'
                             AND exit_attempts=? AND json_extract(sizing,'$.exit_dispatch_ref')=?""",
                          (ref, f"{note}; checking the submitted ticket.", row["id"], attempts, ref))
                return "unconfirmed"
            if ticket and ticket["status"] == "preparing":
                c.execute("UPDATE tickets SET status='cancelled' WHERE id=? AND status='preparing'", (ref,))
            still_current = c.execute(
                """SELECT 1 FROM automation_positions WHERE id=? AND status='exiting'
                   AND exit_attempts=? AND json_extract(sizing,'$.exit_dispatch_ref')=?""",
                (row["id"], attempts, ref),
            ).fetchone()
            if still_current:
                _exit_failed(c, row["id"], attempts, str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
        return "failed"
    with transaction(db_path) as c:
        updated = c.execute("""UPDATE automation_positions SET exit_ref=?, note=? WHERE id=? AND status='exiting'
                     AND exit_attempts=? AND json_extract(sizing,'$.exit_dispatch_ref')=?""",
                  (ref, f"{note}; {reason}"[:400], row["id"], attempts, ref)).rowcount
    if not updated:
        return status
    settled = _settle_exit(db_path, dict(row, status="exiting", exit_ref=ref, exit_order=None,
                                         exit_attempts=attempts), now, expected_ref=ref)
    return settled or status


def _recover_error(db_path, row, now):
    """An error position stays with the exit engine: closed when its shares were sold outside the engine, otherwise
    reopened every ERROR_RETRY_SECONDS so the exit is evaluated and routed again (attempts are already at
    MAX_EXIT_ATTEMPTS, so one more failure returns it to error). Never abandoned, never adopted by strategy sells."""
    with transaction(db_path) as c:
        held = _held(c, row)
        if held == 0:
            _update(c, row["id"], "error", status="closed", closed_at=stamp(now), exit_reason="position_closed",
                    note="Closed outside the exit engine after a failed exit (manual order).")
            _clear_exit_dispatch(c, row["id"])
            return "closed"
        if row["exit_at"] and (now - datetime.fromisoformat(row["exit_at"])).total_seconds() < ERROR_RETRY_SECONDS:
            return None
        note = f"Retrying the failed exit ({row['exit_reason'] or 'exit'}); last: {row['note'] or ''}"[:400]
        if _update(c, row["id"], "error", status="open", note=note):
            _clear_exit_dispatch(c, row["id"])
            return "error_retry"
        return None


def monitor_exits(db_path, *, now=None, option_quotes=None, submit=None):
    """One Tier 1 pass over managed positions: activate fills, settle exits, evaluate stops/targets/time and
    force-flatten 0DTE from 15:30 ET. Called every few seconds by the backend engine task. Returns events."""
    now = now or datetime.now(UTC)
    submit = submit or venues.submit
    with _reader(db_path) as reader:
        if not venues.exists(reader, "automation_positions"):
            return []
        rows = [dict(r) for r in reader.execute(
            """SELECT * FROM automation_positions WHERE status IN ('pending', 'open', 'exiting', 'error')
               ORDER BY created_at""")]
    events = []
    active = []
    for row in rows:
        try:
            if row["status"] == "error":
                result = _recover_error(db_path, row, now)
                if result == "error_retry":
                    row = dict(row, status="open")
                    active.append(row)
                if result:
                    events.append((row["id"], result))
            elif row["status"] == "pending":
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
            if row.get("exit_state") and row["instrument"] == "stock":
                decision, water, last_bar, state_json, reduce = _evaluate_profile(db_path, row, now)
                if (water, last_bar, state_json) != (row["high_water"], row["last_bar"], row["exit_state"]):
                    with transaction(db_path) as c:
                        saved = c.execute("""UPDATE automation_positions SET high_water=?,last_bar=?,exit_state=?
                            WHERE id=? AND status='open' AND exit_state=?""",
                                          (water, last_bar, state_json, row["id"], row["exit_state"])).rowcount
                    if not saved:
                        continue  # A broker fill can resize protection between evaluation and persistence.
                    row = dict(row, high_water=water, last_bar=last_bar, exit_state=state_json)
                if decision is not None:
                    events.append((row["id"], decision.reason, _route_exit(
                        db_path, row, decision, quotes, submit, now,
                        quantity=reduce[0] if reduce else None, levels=reduce[1] if reduce else 0)))
                continue
            decision, water, last_bar = _evaluate(db_path, row, now, quotes)
            if (water, last_bar) != (row["high_water"], row["last_bar"]):
                with transaction(db_path) as c:
                    _update(c, row["id"], "open", high_water=water, last_bar=last_bar)
            if decision is not None and decision.action == "exit":
                events.append((row["id"], decision.reason, _route_exit(db_path, row, decision, quotes, submit, now)))
        except Exception:
            events.append((row["id"], "error"))
    return events


async def run_exit_engine(db_path, interval=2.0, on_events=None):
    """Backend task (main.py lifespan). Never runs in the browser. ``on_events`` (optional) receives each pass's
    events, e.g. for the live verification tool; without it the behavior is unchanged."""
    import logging
    while True:
        try:
            events = await asyncio.to_thread(monitor_exits, db_path)
            if on_events is not None:
                on_events(events)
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
    if plan.get("time_cutoff"):
        return plan["time_cutoff"]
    return None


def _public_position(row):
    plan = json.loads(row["exit_plan"])
    sizing = json.loads(row["sizing"])
    gates = json.loads(row["gates"])
    water = row["high_water"]
    active_stop = risk_rules.ExitPlan.from_dict(plan).active_stop(water if water is not None else plan["entry_price"])[0]
    keys = row.keys() if hasattr(row, "keys") else ()
    profile = json.loads(row["exit_state"]) if "exit_state" in keys and row["exit_state"] else None
    managed = None
    target_adjustments = list((profile or {}).get("target_adjustments") or sizing.get("target_adjustments") or [])
    if profile:
        state = profile["state"]
        active_stop = state["stop"]
        managed = {"horizon": profile.get("horizon"), "profile": profile.get("profile"), "stop": state["stop"],
                   "stop_reason": state.get("stop_reason"), "target": state.get("target"),
                   "breakeven_done": state.get("breakeven_done"), "scaled_levels_done": state.get("scaled_levels_done"),
                   "initial_quantity": state.get("quantity"), "bars_held": state.get("bars_held"),
                   "pending_reduce": profile.get("pending"),
                   "target_adjustments": target_adjustments}
    public_plan = {k: plan.get(k) for k in ("stop_loss", "take_profit", "trail_distance", "time_cutoff", "zero_dte")}
    if plan.get("max_hold_seconds") is not None:
        public_plan["max_hold_seconds"] = plan["max_hold_seconds"]
    return {
        "exit_profile": managed,
        "target_adjustments": target_adjustments,
        "id": row["id"], "symbol": row["symbol"], "code": row["code"], "instrument": row["instrument"],
        "venue": row["venue"], "quantity": row["quantity"], "entry_price": None if sizing.get("entry_price_pending") else row["entry_price"], "status": row["status"],
        "high_water": water, "active_stop": active_stop, "opened_at": row["opened_at"], "last_bar": row["last_bar"],
        "exit_plan": public_plan,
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
                "reason": "AI trade review is off: no AI decision, so news is not consulted."}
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
                      chart_image=cfg["chart_image"], risk_overrides=cfg["risk_overrides"],
                      horizon=cfg.get("horizon"), horizon_mode=cfg.get("horizon_mode", "pinned"),
                      allow_overnight=overnight_permitted(cfg),
                      option_expiry_cutoff=cfg.get("option_expiry_cutoff"),
                      small_portfolio_options_override=bool(cfg.get("small_portfolio_options_override", False)),
                      universe=cfg.get("universe"),
                      exit_profile=cfg.get("exit_profile"),
                      gate_acknowledged=cfg.get("gate_acknowledged"), params=cfg.get("params"),
                      selection=cfg.get("selection"), ai_review=any(m[1] == "openai" for m in members))
    else:
        mode = members[0][1] if members else None
        legacy = news.resolve_news_mode(None, None)
        policy = dict(strategy="ai" if mode in ("openai", None) else mode, news_mode=legacy,
                      ignore_news=legacy == "off", supervisor=False, allow_0dte=False,
                      chart_image=False, risk_overrides={}, horizon=None, horizon_mode="pinned",
                      allow_overnight=overnight_allowed(), option_expiry_cutoff=None,
                      small_portfolio_options_override=False, universe=None,
                      exit_profile=None,
                      gate_acknowledged=None, params=None, selection=None, ai_review=mode in ("openai", None))
    flatten = sorted(p["flatten_at"] for p in positions if p["flatten_at"] and p["status"] != "error")
    latest_news = latest_news or {}
    membership = scanner_membership.run_state(connection, run_id) if venues.exists(connection, "scanner_membership") else None
    managed_symbols = set(membership["managed_symbols"]) if membership else set()
    held_symbols = {p["symbol"] for p in positions}
    focus_map = ((policy.get("universe") or {}).get("focus") or {})
    symbols = []
    auto = bool(cfg) and cfg.get("selection") == AUTO
    if auto:
        from . import strategy_selection
    mode_by_ticker = {ticker: mode for ticker, mode in members}
    ordered_tickers = universe.prioritize_symbols(
        [ticker for ticker, _ in members], held_symbols=held_symbols, focus_map=focus_map
    ) if (held_symbols or focus_map) else [ticker for ticker, _ in members]
    for ticker in ordered_tickers:
        mode = mode_by_ticker[ticker]
        record = signals.get(ticker) or {}
        item = {"symbol": ticker, "mode": mode, "scanner_managed": ticker in managed_symbols,
                "focus": focus_map.get(ticker, universe.default_focus_for(ticker)),
                "category": universe.category_for(ticker),
                "in_position": ticker in held_symbols,
                "signal": signals.get(ticker),
                "sizing": record.get("option_sizing") or record.get("sizing"),
                "news": _news_note(policy, mode, latest_news.get(ticker))}
        if auto:
            item["selection"] = strategy_selection.public(strategy_selection.current(None, run_id, ticker,
                                                                                     connection=connection))
        symbols.append(item)
    gates = next((p["gates"] for p in positions), None)
    sizing = next((p["sizing"] for p in positions), None)
    news_used = [s["symbol"] for s in symbols if s["news"].get("used")]
    level = risk_level(connection, run["book"]) if venues.exists(connection, "paper_risk") else "balanced"
    state = dict(policy, symbols=symbols, scanner_membership=membership, signals={s["symbol"]: s["signal"] for s in symbols}, positions=positions,
                 news_used=news_used,
                 exits=exits[:20], flatten_at=flatten[0] if flatten else None, gates=gates, sizing=sizing,
                 risk_level=level, risk_effective=effective_risk(policy["risk_overrides"], level))
    # run["strategy"] stays the stored strategy id (the desk labels it); the chosen name is run["strategy_name"].
    run_policy = {("strategy_name" if k == "strategy" else k): v for k, v in policy.items()}
    return {"run": run_policy, "state": state}
