"""Schedule reviewed chart decisions and submit them to the local paper ledger."""

import asyncio
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing
from .decisions import authorizing_signal, get_snapshot, request_decision
from .scanner import reducing_actions, screen
from . import chart_render, costs, exits, legacy_intraday, multi_sleeve, news_watch, venues, option_chain, option_strategy, run_handoff, scanner_exit, scanner_membership, signal_params, ticker_ranking, universe
from .risk import risk_level
from .universe import MAX_RUN_SYMBOLS
from datetime import UTC, datetime, timedelta
from functools import partial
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
    LIVE_BOOK, MAX_DECISION_AGE, _account, _observation, _reject_fill, ensure_account,
    has_automation, is_live_book, position, stamp, submit_order, transaction,
)

STRATEGY_ID = "sma-crossover-v1"
AUTO_STRATEGY_ID = "auto-select-v1"
AUTO = "auto"
MULTI_SLEEVE = "multi_sleeve"
MULTI_SLEEVE_STRATEGY = "multi-sleeve-v1"
HIGH_RISK_INTRADAY_STRATEGY = legacy_intraday.HIGH_RISK_INTRADAY_STRATEGY


class AutomationStart(BaseModel):
    symbols: list[Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9.-]{0,15}$")]] = Field(
        default_factory=list, max_length=MAX_RUN_SYMBOLS)
    mode: Literal["sma", "ema", "rsi", "macd", "openai"] = "openai"
    automation_mode: Literal["active", "guided", "legacy"] | None = None
    legacy_mode: bool = False
    require_empty: bool = False
    webull_paper: bool = False
    options: bool = False
    mixed: bool = False
    multi_day_options_sleeve: bool = False
    ai_target_advisor_enabled: bool = False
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
    horizon: Literal["scalp", "intraday", "swing", "multi_sleeve"] | None = None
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
                    Annotated[str, Field(min_length=1, max_length=40)]] = Field(
                        default_factory=dict, max_length=MAX_RUN_SYMBOLS)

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
        if name == HIGH_RISK_INTRADAY_STRATEGY:
            self.params = legacy_intraday.normalize_config(self.params)
            return self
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
        if value in (MULTI_SLEEVE_STRATEGY, HIGH_RISK_INTRADAY_STRATEGY):
            return value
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


def validate_automation_mode(mode, horizon, *, options=False, mixed=False, multi_day_options_sleeve=False):
    if horizon == MULTI_SLEEVE:
        if mode != "active" or options or mixed:
            raise ValueError("Multi-Sleeve requires Active mode and its own experimental options flag.")
        return
    if multi_day_options_sleeve:
        raise ValueError("The experimental options sleeve requires the Multi-Sleeve horizon.")
    if mode != "legacy" and (horizon in ("scalp", "intraday") or options or mixed):
        raise ValueError("Scalp, intraday, options and mixed trading require Legacy mode.")


def start_automation(db_path, settings, *, replace_paused=None, standing_limits=None, require_empty=False):
    if replace_paused:
        with _reader(db_path) as connection:
            previous = _settings(connection, replace_paused) or {"automation_mode": "legacy"}
        inherited = {key: previous[key] for key in ("automation_mode", "horizon_mode", "allow_overnight")
                     if getattr(settings, key) is None and previous.get(key) is not None}
        if settings.legacy_mode:
            inherited.pop("automation_mode", None)
        settings = settings.model_copy(update=inherited)
    multi = settings.horizon == MULTI_SLEEVE or (
        settings.horizon is None and (settings.universe or {}).get("preset") == MULTI_SLEEVE)
    if multi:
        explicit_profile = settings.exit_profile and settings.exit_profile != exits.default_profile(MULTI_SLEEVE).to_dict()
        if (settings.replay or settings.scanner or settings.strategy not in (None, MULTI_SLEEVE_STRATEGY)
                or settings.params or explicit_profile):
            raise ValueError("Multi-Sleeve uses its own daily strategies and per-position exit rules.")
        if settings.horizon_mode == "auto" or settings.allow_overnight is False:
            raise ValueError("Multi-Sleeve requires a pinned daily horizon with overnight holds.")
        settings = settings.model_copy(update={"horizon": MULTI_SLEEVE, "horizon_mode": "pinned", "interval": "1d",
                                               "allow_overnight": True, "selection": None})
    elif settings.strategy == MULTI_SLEEVE_STRATEGY:
        raise ValueError("The Multi-Sleeve strategy requires the Multi-Sleeve horizon.")
    high_risk = settings.strategy == HIGH_RISK_INTRADAY_STRATEGY
    hr_params, hr_cfg = None, None
    if high_risk:
        if settings.replay is not None:
            raise ValueError("High-risk intraday automation requires a live paper run.")
        if (settings.scanner or settings.selection == AUTO or settings.horizon_mode == "auto"
                or settings.multi_day_options_sleeve or settings.ai_target_advisor_enabled):
            raise ValueError("High-risk intraday runs use their own Tier-1 multi-strategy engine.")
        if settings.ai_review is True or settings.supervisor:
            raise ValueError("High-risk intraday automation runs deterministically in Tier 1 without AI review or supervisor.")
        if settings.allow_overnight is True:
            raise ValueError("High-risk intraday automation stays flat by session close (no overnight holds).")
        if settings.interval not in legacy_intraday.SUPPORTED_INTERVALS:
            raise ValueError("High-risk intraday automation supports 1m, 5m, 15m, or 1h candles.")
        expected_horizon = legacy_intraday.HORIZON_BY_INTERVAL[settings.interval]
        if settings.horizon is not None and settings.horizon != expected_horizon:
            raise ValueError(f"High-risk intraday on {settings.interval} candles uses the {expected_horizon} horizon.")
        explicit_profile = settings.exit_profile and settings.exit_profile != exits.default_profile(expected_horizon).to_dict()
        if explicit_profile:
            raise ValueError("High-risk intraday uses per-strategy exit profiles.")
        hr_params = legacy_intraday.normalize_config(settings.params)
        hr_cfg = legacy_intraday.resolve_config(hr_params)
        settings = settings.model_copy(update={
            "mode": "sma", "horizon": expected_horizon, "horizon_mode": "pinned",
            "allow_overnight": False, "params": hr_params, "exit_profile": None,
        })
    auto = settings.selection == AUTO
    if multi:
        mode, chosen, strategy = "sma", MULTI_SLEEVE_STRATEGY, MULTI_SLEEVE_STRATEGY
    elif high_risk:
        mode, chosen, strategy = "sma", HIGH_RISK_INTRADAY_STRATEGY, HIGH_RISK_INTRADAY_STRATEGY
    elif auto:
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
    elif not multi and not high_risk and is_combined(chosen):
        strategy = chosen.lower().replace(" ", "") + "-v1"
    elif not multi and not high_risk:
        strategy = STRATEGY_ID if settings.mode in ("sma", "openai") else settings.mode + "-crossover-v1"
    replay = settings.replay
    if settings.legacy_mode and settings.automation_mode not in (None, "legacy"):
        raise ValueError("Legacy opt-in conflicts with the selected automation mode.")
    automation_mode = settings.automation_mode or ("legacy" if replay is not None or settings.legacy_mode else "active")
    if high_risk and automation_mode != "legacy":
        raise ValueError("High-risk intraday automation requires Legacy mode.")
    if replay is None:
        validate_automation_mode(automation_mode, settings.horizon, options=settings.options, mixed=settings.mixed,
                                 multi_day_options_sleeve=settings.multi_day_options_sleeve)
        if automation_mode == "guided" and (auto or settings.scanner or settings.supervisor or settings.horizon):
            raise ValueError("Guided mode cannot start strategy automation.")
    resolved_universe = None
    if settings.universe is not None or multi and not settings.symbols and "symbol" not in settings.model_fields_set:
        if replay:
            raise ValueError("Replay uses its recorded symbol.")
        resolved_universe = universe.resolve_universe(settings.universe or {"preset": MULTI_SLEEVE})
        symbols = resolved_universe["symbols"]
        symbol = symbols[0]
    else:
        symbol = settings.symbol.upper()
        symbols = settings.symbols or [symbol]
    auto_horizon = auto and not replay and (
        settings.horizon_mode == "auto" or (settings.horizon is None and resolved_universe is not None)
        or (automation_mode == "active" and settings.horizon is None and settings.horizon_mode != "pinned")
    )
    default_active_horizon = replay is None and automation_mode == "active" and settings.horizon is None
    if replay is None and automation_mode == "active":
        if settings.allow_overnight is False:
            raise ValueError("Active automation requires overnight holds.")
        if default_active_horizon and not auto_horizon:
            settings = settings.model_copy(update={"horizon": "swing", "interval": "1d"})
        elif auto_horizon:
            settings = settings.model_copy(update={"interval": "1d"})
    effective_allow_overnight = (
        (True if settings.allow_overnight is None else bool(settings.allow_overnight))
        if auto_horizon or default_active_horizon else settings.allow_overnight
    )
    effective_expiry_cutoff = settings.option_expiry_cutoff or (
        "day_before" if (effective_allow_overnight or auto_horizon or settings.options) else None
    )
    if not multi and not auto_horizon and settings.horizon and settings.interval not in exits.HORIZON_INTERVALS[settings.horizon]:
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
            automation_mode=automation_mode,
        )
    elif settings.horizon and not multi and not high_risk:
        # Wave 7: a stored scorecard that fails the current strategy gate needs an explicit acknowledgement (409).
        # AS4-1: every symbol of a fixed multi-symbol run trades this strategy, so each one's evidence is checked.
        from .recommend import require_acknowledgement
        for ticker in symbols:
            require_acknowledgement(db_path, ticker, settings.horizon, chosen, settings.interval,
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
        if settings.options and (replay or (mode != "openai" and not high_risk)):
            raise ValueError("Options automation requires a live run with AI trade review.")
        if settings.webull_paper and replay:
            raise ValueError("Webull paper automation requires a live run.")
        ensure_account(connection, book, symbol, replay.cursor if replay else None)
        if replay is None and venues.exists(connection, "guided_plans") and connection.execute(
            "SELECT 1 FROM guided_plans WHERE book = ? AND status = 'active'", (book,),
        ).fetchone():
            raise ValueError("Pause this portfolio's Guided Investing plan before starting automation.")
        active = connection.execute("SELECT * FROM paper_automation_runs WHERE book = ? AND enabled = 1", (book,)).fetchone()
        if replace_paused and (not active or active["id"] != replace_paused or not paused(active)):
            raise ValueError("The paused run changed. Review the current run before starting fresh.")
        if replace_paused:
            from .run_pause import _pending_webull
            if _pending_webull(connection, replace_paused):
                raise ValueError("Webull paper still has unresolved automated entries.")
        if active and (require_empty or settings.require_empty):
            raise ValueError(
                "Stop the current automation before starting a template."
                if require_empty else "Stop the current automation before starting a new run."
            )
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
        if multi:
            overrides["allow_0dte"] = 0
        # The optional chart image compares a drawn SMA crossover, so it stays with the legacy SMA review path.
        chart_image = int(bool(settings.chart_image and mode == "openai" and not auto))
        profile = (settings.exit_profile or exits.default_profile(settings.horizon).to_dict()) if (
            not auto_horizon and settings.horizon
        ) else None
        connection.execute(
            """INSERT INTO automation_run_settings
               (run, strategy, ignore_news, supervisor, allow_0dte, risk_overrides, chart_image,
                horizon, exit_profile, gate_acknowledged, params_json, mode)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (run_id, chosen, int(settings.news_mode == "off"), int(settings.supervisor and mode == "openai"),
             int(bool(overrides.get("allow_0dte"))), json.dumps(overrides), chart_image,
             None if auto_horizon else settings.horizon,
             json.dumps(profile) if profile else None,
             None if settings.gate_acknowledged is None else int(settings.gate_acknowledged),
             json.dumps(settings.params, separators=(",", ":")) if settings.params is not None else None, automation_mode),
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
            if multi:
                extra_limits.update(multi_day_options_sleeve=settings.multi_day_options_sleeve,
                                    ai_target_advisor_enabled=settings.ai_target_advisor_enabled)
            if high_risk and hr_cfg is not None:
                eff_max_pos = hr_cfg.max_position_pct
                if "max_position_pct" in overrides:
                    eff_max_pos = min(eff_max_pos, float(overrides["max_position_pct"]))
                extra_limits.update(
                    daily_loss=hr_cfg.daily_loss_limit,
                    max_positions=hr_cfg.max_positions,
                    max_position_pct=eff_max_pos,
                    max_open_stop_risk=hr_cfg.max_open_stop_risk,
                    high_risk_intraday=hr_params,
                )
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
    if not replay:
        from . import daily_history_sync
        daily_history_sync.wake()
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
    if cfg and cfg["automation_mode"] == "guided" and run["replay_start"] is None:
        raise ValueError("Guided plans do not schedule strategy orders.")
    auto_horizon = bool(cfg and cfg.get("horizon_mode") == "auto")
    interval_ok = (request.interval in INTERVAL_MINUTES) if auto_horizon else (request.interval == run["interval"])
    if cfg and cfg["automation_mode"] == "active" and run["replay_start"] is None:
        interval_ok = request.interval == "1d"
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
    ended = _candle_end(start, request.interval)
    cutoff = ended = stamp(ended)
    daily = request.interval == "1d" and not request.replay
    if daily:
        # A daily candle completes at the close, when no order can go out: it is decided at the next regular open.
        from .run_pause import next_open
        cutoff = stamp(next_open(datetime.fromisoformat(ended)))
    candle = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    candle_interval = request.interval
    with transaction(db_path) as connection:
        run = _run(connection, run_id)
        if not run["enabled"]:
            return {"status": "stopped"}
        if paused(run):
            return {"status": "paused"}
        if run["strategy"] == MULTI_SLEEVE_STRATEGY:
            return {"status": "portfolio_managed"}
        clock = _scope_clock(connection, run, request)
        existing = connection.execute(
            """SELECT 1 FROM paper_automation_jobs WHERE book = ? AND strategy = ? AND symbol = ?
               AND interval = ? AND candle = ?""",
            (run["book"], run["strategy"], request.symbol.upper(), candle_interval, candle),
        ).fetchone()
        if existing:
            return {"status": "already_handled"}
        if cutoff > clock or ended <= run_floor(run):
            return {"status": "outside_run"}
        added = connection.execute(
            """SELECT change.value->>'at' FROM scanner_membership m, json_each(m.changes_json) AS change
               WHERE m.run=? AND change.value->>'symbol'=? AND change.value->>'action'='added'
               ORDER BY change.key LIMIT 1""", (run_id, request.symbol.upper()),
        ).fetchone()
        if added and datetime.fromisoformat(ended) <= datetime.fromisoformat(added[0]):
            return {"status": "outside_run"}
        job_id = str(uuid4())
        from . import standing
        version = standing.settings(connection, run_id)[0] if run["replay_start"] is None else None
        if version is not None and standing.armed(connection):
            day = standing._day(datetime.fromisoformat(cutoff))
            prepared = connection.execute("SELECT opened,closed,prepared_at FROM standing_run_days WHERE run=? AND session=?",
                                          (run_id, day)).fetchone()
            if not prepared or not daily and (not prepared["opened"] < cutoff <= prepared["closed"]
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
        exited_at = _last_exit(connection, run["book"], request.symbol.upper(),
                               datetime.fromisoformat(clock)) if auto and not request.replay else None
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
            record, crossover, decision = _enrich_auto(db_path, snapshot, cfg, selection=selection, held=held,
                                                       previous=prior_record, options=options, level=level,
                                                       basis=basis, live=not request.replay, exited_at=exited_at,
                                                       reviewed=mode == "openai")
            # Size and order with the profile frozen for the strategy that fired.
            sym_cfg = _entry_cfg(_symbol_cfg(cfg, selection=selection, interval=request.interval), snapshot["facts"])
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
    if cfg and not request.replay and (snapshot["facts"].get("allowed_order") or {}).get("action") == "buy":
        _warm_returns(db_path, run["book"], request.symbol.upper())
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
            hr_why = (snapshot["facts"].get("high_risk_entry") or {}).get("explanation")
            reason = decision["reason"] if decision else (hr_why or "No eligible deterministic order.")
            if blocked := snapshot["facts"].get("entry_blocked"):
                reason = f"{reason} {blocked}"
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
            is_hr = bool(cfg) and cfg["strategy"] == HIGH_RISK_INTRADAY_STRATEGY
            registry = is_hr or (bool(cfg) and (is_combined(cfg["strategy"]) or cfg.get("params") is not None))
            use_cfg = _entry_cfg(cfg, snapshot["facts"]) if is_hr else cfg
            hr_label = ((snapshot["facts"].get("high_risk_entry") or {}).get("primary_strategy")
                        or HIGH_RISK_INTRADAY_STRATEGY) if is_hr else (cfg["strategy"] if registry else mode.upper())
            result = _apply_indicator(connection, run_id, job_id, snapshot, hr_label, cfg=use_cfg, level=level,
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
            quotes = _option_quotes(db_path, [target["code"]], partial(_quotes_now, db_path)) \
                if target["instrument"] == "option" else {}
            status = _route_exit(db_path, target, reversal, quotes, venues.submit, datetime.now(UTC),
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
    allowed = facts.get("allowed_order")
    is_hr = bool(cfg) and cfg.get("strategy") == HIGH_RISK_INTRADAY_STRATEGY
    hr_option_buy = (
        is_hr and run["replay_start"] is None and isinstance(allowed, dict)
        and allowed.get("action") == "buy" and allowed.get("instrument") == "option"
    )
    if not run["enabled"] or paused(run) or snapshot["missing"] or (
            facts["market_data"] == "constructed" and not run["test_mode"]):
        _skip(connection, job_id, "Stopped or insufficient eligible evidence.")
    elif not run["replay_start"] and datetime.now(UTC) - datetime.fromisoformat(job["cutoff"]) > MAX_DECISION_AGE:
        _skip(connection, job_id, "Expired signal.")
    elif signal not in ("up", "down"):
        _skip(connection, job_id, f"No {label} crossover.", "no_order")
    elif hr_option_buy:
        plan = facts.get("option_plan") or {}
        qty = min(int(plan.get("quantity") or 0), int(allowed.get("max_quantity") or 0))
        if plan.get("action") != "buy" or plan.get("code") != allowed.get("code") or not plan.get("exit_plan") or qty <= 0:
            _skip(connection, job_id, plan.get("reason") or "No eligible deterministic option order.", "no_order")
            return dict(_job(connection, run_id, job_id))
        link = venues.linked(connection, job["book"])
        basis = json.loads(link["snapshot"]) if link else portfolio_equity(connection, job["book"])
        equity = risk_rules._num((basis or {}).get("value" if link else "equity"))
        if not equity or equity <= 0:
            _skip(connection, job_id, "Current portfolio equity is unavailable.", "no_order")
            return dict(_job(connection, run_id, job_id))
        o, hr = _high_risk_sizing_settings(cfg, facts, level)
        opt_stop = (plan.get("exit_plan") or {}).get("stop_loss")
        per_contract_risk = (
            max(0.0, float(plan["limit"]) - float(opt_stop)) if opt_stop is not None else float(plan["limit"])
        ) * 100.0
        small_override = _small_portfolio_option_override_active(connection, job["book"], equity, qty, plan)
        if not small_override and per_contract_risk > 0:
            room = equity * hr.max_open_stop_risk - _book_stop_risk(connection, job["book"])
            if not math.isfinite(room) or room <= 0:
                _skip(connection, job_id, "The portfolio has no remaining stop-risk budget.", "no_order")
                return dict(_job(connection, run_id, job_id))
            max_budget = min(room, equity * o["risk_pct"])
            qty = min(qty, int(math.floor((max_budget + 1e-9) / per_contract_risk)))
            if qty <= 0:
                _skip(connection, job_id, "Option stop risk exceeds the per-trade or portfolio stop-risk budget at current equity.", "no_order")
                return dict(_job(connection, run_id, job_id))
        opt_stop_risk = per_contract_risk * qty
        refusal = (
            _overnight_refusal(cfg)
            or _entry_time_refusal(cfg, datetime.now(UTC))
            or _entry_refusal(connection, job["book"], job["symbol"], job=job)
            or _position_size_refusal(connection, job["book"], plan["limit"], qty, option=True,
                                      extra_stop_risk=opt_stop_risk,
                                      max_trade_risk_pct=None if small_override else o["risk_pct"])
        )
        if refusal:
            _skip(connection, job_id, refusal, "no_order")
            return dict(_job(connection, run_id, job_id))
        connection.execute("UPDATE paper_automation_jobs SET status='routing', reason=? WHERE id=?",
                           (f"{label} signalled {signal}; routing deterministic option order.", job_id))
        if routed is not None:
            routed.append((facts, "buy", qty, None, plan.get("gates")))
        return dict(_job(connection, run_id, job_id))
    elif signal == "down" and not facts["account"]["shares"]:
        _skip(connection, job_id, "Downward crossover while flat.", "no_order")
    else:
        side = "buy" if signal == "up" else "sell"
        # Replay runs (browser-stepped, legacy) keep the configured sizes. Live runs size by risk.
        qty = facts["order_size"] if side == "buy" else min(facts["sell_size"], facts["account"]["shares"])
        entry = None
        live = bool(cfg) and run["replay_start"] is None
        if allowed and allowed.get("instrument") == "stock" and "option_plan" in facts:
            facts = {k: v for k, v in facts.items() if k != "option_plan"}
        if side == "buy" and cfg is None and run["replay_start"] is None:
            from . import standing
            refusal = standing.entry_refusal(connection, job["book"], datetime.now(UTC), job=job)
            if refusal:
                _skip(connection, job_id, refusal, "no_order")
                return dict(_job(connection, run_id, job_id))
        if run["replay_start"] is None and side == "sell":
            if allowed and _book_entry_position(connection, job["book"], job["symbol"]):
                _skip(connection, job_id, "An exit engine owns exposure on this ticker.", "no_order")
                return dict(_job(connection, run_id, job_id))
            refusal = _sell_refusal(connection, run_id, job["symbol"])
            if refusal:
                _skip(connection, job_id, refusal, "no_order")
                return dict(_job(connection, run_id, job_id))
            qty = _exit_quantity(connection, run_id, job["symbol"], facts["account"]["shares"])
            if qty <= 0:
                _skip(connection, job_id, "No assigned shares available to sell.", "no_order")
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
            if qty:
                facts, qty, refusal = _at_the_open(connection, job, facts, qty)
                entry = refusal or entry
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
        order = submit_order(connection, job["book"], job["symbol"], side, job_id, qty, job["cursor"],
                             **(_opening_limit(job, facts) if entry else {}))
        connection.execute("UPDATE paper_automation_jobs SET order_id=?,status=?,reason=? WHERE id=?",
                           (order["id"], "pending" if order["status"] == "pending" else "skipped",
                            order["reason"] or f"{label} {'signalled' if combined else 'crossed'} {signal}.", job_id))
        if run["replay_start"] is None and side == "sell" and order["status"] == "pending":
            _claim_for_exit(connection, run_id, job["symbol"], order["id"], f"{label} {signal} signal")
        if entry and order["status"] == "pending":
            _insert_position(connection, run, job, code=job["symbol"], instrument="stock", venue="local",
                             quantity=qty, entry_price=facts["close"], plan=entry["plan"], sizing=_resized(entry["sizing"], qty),
                             gates=entry["gates"], order_id=order["id"], exit_state=_requantify(entry.get("exit_state"), qty))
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
            price = _exit_price(db_path, dict(plan, instrument="option"), option_chain.quotes(db_path, [plan["code"]]))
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
    with _reader(db_path) as connection:   # AS2-2: warm for every saved decision; the entry check needs it
        job = _job(connection, run_id, job_id)
    if job:
        _warm_returns(db_path, job["book"], job["symbol"])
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
            reviewer = decision["reviewer"]
            skipped_wait = reviewer.get("status") == "skipped_wait" and decision["proposal"] in ("hold", "wait")
            if decision["status"] != "valid" or (not skipped_wait and reviewer["answers"].get("verdict") != "accept"):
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
        if run["replay_start"] is None and action == "sell" and "option_plan" not in facts:
            quantity = _exit_quantity(connection, run_id, job["symbol"], quantity)
            if not quantity:
                _skip(connection, job_id, "No assigned shares available to sell.", "no_order")
                return
        if "option_plan" in facts or venues.linked(connection,job["book"]):
            entry_gates = None
            if live and action == "buy" and "option_plan" not in facts:
                # A Webull-routed STOCK entry passes the same Level 1 gate before any network submission.
                entry_gates, refusal = _stock_quote_gate(connection, job["symbol"], datetime.now(UTC),
                                                         interval=job["interval"])
                if not refusal:
                    facts, quantity, refusal = _at_the_open(connection, job, facts, quantity)
                if refusal:
                    _skip(connection, job_id, refusal, "no_order")
                    return
            connection.execute("UPDATE paper_automation_jobs SET status='routing' WHERE id=?",(job_id,))
            if action == "sell" and venues.linked(connection, job["book"]):
                _claim_webull_exit(connection, run_id, job["symbol"], job_id, why)
            return facts,action,quantity,entry_gates
        entry = None
        if cfg and action == "buy" and run["replay_start"] is None:
            quantity, entry = _live_stock_entry(connection, job["symbol"], _snapshot(connection, job["snapshot_id"]),
                                                cfg, risk_level(connection, job["book"]))
            if quantity:
                facts, quantity, refusal = _at_the_open(connection, job, facts, quantity)
                entry = refusal or entry
            if not quantity:
                _skip(connection, job_id, entry, "no_order")
                return
            if allowed:
                quantity = min(quantity, decision["quantity"])
        order = submit_order(connection, job["book"], job["symbol"], action, decision_id,
                             quantity, job["cursor"], **(_opening_limit(job, facts) if entry else {}))
        connection.execute("UPDATE paper_automation_jobs SET order_id = ?, status = ?, reason = ? WHERE id = ?",
                           (order["id"], "pending" if order["status"] == "pending" else "skipped",
                            order["reason"], job_id))
        if run["replay_start"] is None and action == "sell" and order["status"] == "pending":
            _claim_for_exit(connection, run_id, job["symbol"], order["id"], why)
        if entry and order["status"] == "pending":
            _insert_position(connection, run, job, code=job["symbol"], instrument="stock", venue="local",
                             quantity=quantity, entry_price=facts["close"], plan=entry["plan"],
                             sizing=_resized(entry["sizing"], quantity), gates=entry["gates"], order_id=order["id"],
                             exit_state=_requantify(entry.get("exit_state"), quantity))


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
                    elif detail := facts.get("multi_sleeve_entry"):
                        job.update(signal_label=detail["sleeve"], event_status=detail["event_status"])
                    elif hr_detail := facts.get("high_risk_entry"):
                        job["crossover"] = (facts.get("strategy_signal") or {}).get("crossover")
                        job["signal_label"] = hr_detail.get("primary_strategy") or f"high-risk ({hr_detail.get('tier')})"
                        job["explanation"] = hr_detail.get("explanation")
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
    return {"run": dict(run, scanner=scanner, paused=pause is not None, pause=pause,
                        recovery=run_pause.recovery_state(db_path) if run["replay_start"] is None else None, **extra["run"], **lifecycle),
            "account": {"cash": account["cash"], "shares": account["shares"]}, "jobs": jobs, "events": history,
            **extra["state"]}


# ---------------------------------------------------------------------------
# Wave 2: run settings, risk overrides, deterministic strategy signals and the
# Tier 1 exit engine. Everything below is pure Python with no LLM calls. Exits
# run from a backend task (main.py lifespan), never from the browser.
# ---------------------------------------------------------------------------

from dataclasses import fields as _dc_fields, replace as _dc_replace
from decimal import Decimal
from functools import lru_cache
import math
import threading
import time as _time

from . import indicators, risk as risk_rules, signal_core
from .bar_reads import EXIT_QUOTE_MAX_AGE_MS, completed_minutes, fresh_trade, new_bars
from .signal_core import (COMPONENT_LABELS, MODE_STRATEGIES, SIGNAL_STRATEGY_DESCRIPTIONS, auto_decision,
                          edge_of as _edge, holds_overnight, is_combined, policy_covers, resolve_strategy,
                          runnable_strategies, signal_strategies, strategy_spec)
from .paper import _last_trade, holdings as paper_holdings
from .timeframes import INTERVAL_MINUTES, session_bounds, trading_bounds

_OPTION_LIMIT_KEYS = ("max_spread_abs", "max_spread_pct", "min_bid_size", "min_ask_size", "min_volume",
                      "min_open_interest", "max_quote_age_ms", "max_spot_skew_ms")


def _risk_bounds():
    """key -> (default, low, high, kind). Liquidity keys can only tighten the risk.py defaults."""
    ex, zx = option_strategy.EXIT_DEFAULTS, option_strategy.ZERO_DTE_EXIT_DEFAULTS
    sizing = signal_core.SIZING_DEFAULTS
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
        "stock_stop_atr_mult": (sizing["stock_stop_atr_mult"], 0.25, 10.0, "float"),
        "stock_stop_pct": (sizing["stock_stop_pct"], 0.001, 0.25, "float"),
        "stock_take_profit_r": (2.0, 0.0, 20.0, "float"),
        "stock_slippage": (sizing["stock_slippage"], 0.0, 1.0, "float"),
        "max_position_pct": (risk_rules.DEFAULT_MAX_POSITION_PCT, 0.01, 1.0, "float"),
        "reduce_fraction": (risk_rules.DEFAULT_REDUCE_FRACTION, 0.05, 1.0, "float"),
        "stock_trail_atr_mult": (sizing["stock_trail_atr_mult"], 0.0, 10.0, "float"),
        "atr_period": (sizing["atr_period"], 2, 100, "int"),
        **risk_rules.MULTI_SLEEVE_BOUNDS,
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
    level = risk_rules.risk_profile(level).level
    multi_config = multi_sleeve.resolve_config(level, overrides)
    for key in risk_rules.MULTI_SLEEVE_BOUNDS:
        merged[key] = getattr(multi_config, key)
    if "risk_pct" not in (overrides or {}):
        merged["risk_pct"] = risk_rules.RISK_PCT.get(level or "balanced", risk_rules.RISK_PCT["balanced"])
    return merged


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
    for name in signal_strategies():
        label, text = SIGNAL_STRATEGY_DESCRIPTIONS.get(
            name, (COMPONENT_LABELS.get(name, name), f"Evaluates the {COMPONENT_LABELS.get(name, name)} signal.")
        )
        strategies.append({"name": name, "label": label, "description": text, "kind": "signal"})
    for item in indicators.list_strategies():
        parts = [COMPONENT_LABELS.get(c, c) for c in item["components"]]
        rule = "all components agree" if item["agreement"] == "all_agree" else \
            f"weighted vote reaches {item['threshold']:g}"
        text = f"Combines {', '.join(parts)}; trades when {rule}."
        if item.get("regime_filter"):
            text += " Trades only in a trending regime."
        strategies.append({"name": item["name"], "label": item["name"], "description": text, "kind": "combined"})
    return {"strategies": strategies, "risk_defaults": dict(RISK_DEFAULTS), "news_available": news.configured(),
            "risk_override_bounds": {key: {"min": bound[1], "max": bound[2], "kind": bound[3]}
                                     for key, bound in RISK_BOUNDS.items()},
            "multi_sleeve": {"interval": "1d", "target_vol_by_level": dict(risk_rules.MULTI_SLEEVE_TARGET_VOL),
                             "max_open_stop_risk_by_level": dict(risk_rules.MULTI_SLEEVE_STOP_RISK),
                             "options": {"enabled": False, "experimental": True, "dte": [30, 60], "delta": [.55, .70]},
                             "ai_target_advisor_enabled": False},
            "high_risk_intraday": legacy_intraday.catalog_payload(),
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
               automation_mode=row["mode"] if "mode" in keys else "legacy",
               legacy_mode="mode" not in keys or row["mode"] == "legacy",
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
    if horizon_val == MULTI_SLEEVE:
        out["multi_day_options_sleeve"] = bool(limits.get("multi_day_options_sleeve"))
        out["ai_target_advisor_enabled"] = bool(limits.get("ai_target_advisor_enabled"))
        out["allow_0dte"] = False
        out["option_expiry_cutoff"] = "day_before"
    return out


# --- Strategy signals -------------------------------------------------------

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


def _high_risk_sizing_settings(cfg, facts, level):
    """Effective risk/position sizing settings for high-risk-intraday-v1 (strictly scoped to this strategy)."""
    hr = legacy_intraday.resolve_config((cfg or {}).get("params"))
    overrides = (cfg or {}).get("risk_overrides") or {}
    o = effective_risk(overrides, level)
    hr_entry = (facts or {}).get("high_risk_entry") or {}
    risk_pct = float(cfg.get("_effective_risk_pct") or hr_entry.get("risk_pct") or hr.risk_pct)
    max_pos = hr.max_position_pct
    if "max_position_pct" in overrides:
        max_pos = min(max_pos, float(overrides["max_position_pct"]))
    max_pos = min(max_pos, float(cfg.get("max_position_pct", hr.max_position_pct)))
    return dict(
        o,
        risk_pct=min(risk_pct, legacy_intraday.MAX_RISK_PCT),
        max_position_pct=min(max_pos, legacy_intraday.MAX_POSITION_PCT),
    ), hr


def _option_plan(db_path, facts, cfg, level, crossover, now=None, *, snapshot=None):
    """option_strategy.candidate with the run's allow_0dte, risk_pct, max_contracts, position cap and exits."""
    now = now or datetime.now(UTC)
    if cfg.get("strategy") == HIGH_RISK_INTRADAY_STRATEGY:
        o, _hr = _high_risk_sizing_settings(cfg, facts, level)
        effective_cap = o["max_position_pct"]
    else:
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
    high_risk = name == HIGH_RISK_INTRADAY_STRATEGY
    registry = (not high_risk) and (is_combined(name) or cfg.get("params") is not None)
    if high_risk:
        candle = facts["candle_timestamp"]
        bars = [c for c in snapshot["candles"] if c["timestamp"] <= candle]
        hr_eval = legacy_intraday.evaluate_ensemble(
            bars, candle, cfg.get("params"),
            horizon=cfg.get("horizon") or "intraday",
            interval=facts.get("interval"),
        )
        sig_val = int(hr_eval["signal"])
        # Single-bar pulse triggers: every fresh +1/-1 pulse fires unless re-seeding after downtime/pause.
        crossover = None if reseed else ("up" if sig_val > 0 else "down" if sig_val < 0 else None)
        votes = [
            {"name": strat, "signal": comp["signal"], "weight": None,
             "confidence": comp["strength"], "ready": hr_eval["ready"], "reason": comp["reason"]}
            for strat, comp in hr_eval["components"].items()
        ]
        record = {
            "strategy": HIGH_RISK_INTRADAY_STRATEGY,
            "signal": sig_val,
            "score": hr_eval["score"],
            "regime": hr_eval["regime"],
            "ready": hr_eval["ready"],
            "votes": votes,
            "reasons": [hr_eval["explanation"]],
            "candle": candle,
            "crossover": crossover,
            "high_risk": {
                "tier": hr_eval["tier"],
                "fired": hr_eval["fired"],
                "primary_strategy": hr_eval["primary_strategy"],
                "confluence": hr_eval["confluence"],
                "risk_pct": hr_eval["risk_pct"],
                "max_position_pct": hr_eval["max_position_pct"],
            },
        }
        facts["strategy_signal"] = {
            k: record[k] for k in ("strategy", "signal", "score", "regime", "ready", "crossover")
        }
        facts.setdefault("signals", {})[name] = dict(facts["strategy_signal"])
        facts["high_risk_entry"] = {
            "tier": hr_eval["tier"],
            "fired": hr_eval["fired"],
            "primary_strategy": hr_eval["primary_strategy"],
            "confluence": hr_eval["confluence"],
            "risk_pct": hr_eval["risk_pct"],
            "max_position_pct": hr_eval["max_position_pct"],
            "exit_profile": hr_eval["exit_profile"],
            "regime": hr_eval["regime"],
            "rvol": hr_eval.get("rvol"),
            "explanation": hr_eval["explanation"],
        }
        legacy_missing = (facts.get("signal") or {}).get("explanation")
        snapshot["missing"] = [
            item for item in snapshot["missing"]
            if item not in ("both completed-candle SMAs", legacy_missing)
        ]
        if hr_eval.get("exit_profile"):
            cfg = dict(cfg, exit_profile=hr_eval["exit_profile"])
    elif registry:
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
    if live:
        candle = facts["candle_timestamp"]
        completed = [bar for bar in snapshot["candles"] if bar["timestamp"] <= candle]
        record.update(exit_regime=signal_core.exit_regime(completed, candle), interval=facts.get("interval"), reseeded=reseed)
    exit_position = next((p for p in held if (p["instrument"] == "stock" or options)
                          and p["status"] == "open" and not p["profile"]
                          and crossover == ("down" if p["direction"] == "long" else "up")), None)
    _finish_enrich(db_path, snapshot, cfg, record, crossover, options=options, level=level, basis=basis, live=live,
                   held=held, exit_position=exit_position)
    return record, crossover


def _entry_blocked(snapshot, held, shares):
    """Why a signal led to no order, for the owner: the first reason that applies, or None when none is known."""
    facts = snapshot["facts"]
    symbol = facts["symbol"]
    if snapshot["missing"]:
        return f"Missing: {', '.join(snapshot['missing'])}."
    if facts["market_data"] == "constructed":
        return "The price data is constructed, not real."
    if held:
        return f"This run already holds a position in {symbol}."
    if shares:
        return (f"The account already holds {shares} {symbol} share{'' if shares == 1 else 's'} that this run did not buy, "
                f"so it buys nothing more in {symbol}.")
    reasons = [plan.get("reason") for plan in (facts.get("option_plan") or {}, facts.get("sizing") or {})]
    return " ".join(dict.fromkeys(reason for reason in reasons if reason)) or None


def _finish_enrich(db_path, snapshot, cfg, record, crossover, *, options, level, basis, live,
                   held=(), exit_position=None):
    """Run policy, risk sizing and the option plan on the frozen facts, then persist the snapshot."""
    facts = snapshot["facts"]
    facts.update(allow_0dte=cfg["allow_0dte"], risk_overrides=cfg["risk_overrides"], news_mode=cfg["news_mode"])
    _freeze_entry_policy(facts, cfg)
    if live:
        if cfg.get("strategy") == HIGH_RISK_INTRADAY_STRATEGY:
            o, _hr = _high_risk_sizing_settings(cfg, facts, level)
        else:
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
    shares = int((facts.get("account") or {}).get("shares") or 0)
    if options and (not live or (crossover and not held and not shares)):
        facts["option_plan"] = _option_plan(db_path, facts, cfg, level, crossover, snapshot=snapshot if live else None)
    if live:
        plan = facts.get("option_plan") or {}
        allowed = None
        if not snapshot["missing"] and facts["market_data"] != "constructed":
            if exit_position:
                allowed = dict(action="sell", instrument=exit_position["instrument"], code=exit_position["code"],
                               position_id=exit_position["id"], max_quantity=exit_position["quantity"])
            elif not held and not shares and plan.get("action") == "buy":
                allowed = dict(action="buy", instrument="option", code=plan["code"], position_id=None,
                               max_quantity=plan["quantity"])
            elif not held and not shares and crossover == "up" and (not options or facts.get("mixed")):
                quantity = int((facts.get("sizing") or {}).get("quantity") or 0)
                if quantity:
                    allowed = dict(action="buy", instrument="stock", code=facts["symbol"], position_id=None,
                                   max_quantity=quantity)
        facts["allowed_order"] = allowed
        if not allowed and not exit_position and (crossover == "up" or options and crossover == "down"):
            facts["entry_blocked"] = _entry_blocked(snapshot, held, shares)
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
        "SELECT * FROM automation_positions WHERE run=? AND symbol=? AND status IN ('pending','open','exiting','error','unresolved_exit')",
        (run_id, symbol)).fetchall()
    from .standing import position_settings

    def profile_managed(row):
        if row["exit_state"]:
            return True
        if row["instrument"] != "option":
            return False
        pos_cfg = position_settings(connection, row) or _settings(connection, run_id)
        if pos_cfg and pos_cfg.get("strategy") == HIGH_RISK_INTRADAY_STRATEGY:
            entry_job = row["entry_job"] if "entry_job" in keys else None
            snap = None
            if entry_job:
                srow = connection.execute("SELECT snapshot_id FROM paper_automation_jobs WHERE id=?",
                                          (entry_job,)).fetchone()
                snap = _snapshot(connection, srow[0]) if srow and srow[0] else None
            entry_prof = _run_profile(_entry_cfg(pos_cfg, (snap or {}).get("facts")))
            return bool(entry_prof and not entry_prof.signal_reversal)
        if _plan_of(row).premium_atr is None:
            return False
        profile = _run_profile(pos_cfg)
        return bool(profile and profile.horizon == "scalp" and not profile.signal_reversal)

    return [{"strategy": row["entry_strategy"] if "entry_strategy" in keys else None,
             "params": json.loads(row["entry_params"]) if "entry_params" in keys and row["entry_params"] else None,
             "profile": profile_managed(row), "direction": _position_direction(row), "status": row["status"],
             "id": row["id"], "code": row["code"], "instrument": row["instrument"], "quantity": row["quantity"]}
            for row in rows]


def _columns(connection, table):
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def _enrich_auto(db_path, snapshot, cfg, *, selection, held, previous, options, level, basis=None, live=False,
                 exited_at=None, reviewed=False):
    """Evaluate the selection and the run's open positions (signal_core.evaluate_strategies) and freeze the result as
    facts["authorizing"]. Pure Python, no model call."""
    facts = snapshot["facts"]
    interval = str(facts.get("interval") or (selection or {}).get("interval") or "")
    active = (selection or {}).get("active") or [] if (selection or {}).get("status") == "active" else []
    result = signal_core.evaluate_strategies(
        bars=snapshot["candles"], candle=facts["candle_timestamp"], interval=interval, active=active,
        positions=held or (), previous=previous, shares=int((facts.get("account") or {}).get("shares") or 0),
        options=options, mixed=bool(facts.get("mixed")), risk_level=level, exited_at=exited_at, reviewed=reviewed,
        # PAPER's own rules: a new run may enter on a state that already stands, and a candle without a price still
        # updates the states.
        first_is_edge=True, may_lack_candle=True)
    decision, record, signals = result.decision, result.record, result.signals
    fired, crossover = decision["fired"], decision["direction"]
    facts["signals"] = signals
    facts["authorizing"] = {
        "direction": crossover, "strategies": fired, "params": {n: signals[n]["params"] for n in fired},
        "groups": decision.get("groups_fired") or [], "opposing": decision.get("opposing") or [],
        "skip_category": decision.get("skip_category"),
        "label": decision["label"], "reason": decision["reason"], "conflict": decision["conflict"],
        "exit": decision["exit"], "active": record["active"],
        "entry_rule": "state" if fired and result.from_state.issuperset(fired) else "edge",
        # What the evidence behind the strategy that fired tested (strategy_selection._policy): the stock, not an option.
        "policy": next((m.get("policy") for m in active if fired and m["strategy"] == fired[0]), None),
        "selection_source": (selection or {}).get("source"), "selection_status": (selection or {}).get("status"),
        "selection_id": (selection or {}).get("id"),
    }
    facts["strategy_signal"] = {"strategy": AUTO, "signal": record["signal"], "score": record["score"],
                                "regime": record["regime"] if fired else "unknown", "ready": record["ready"],
                                "crossover": crossover}
    # The legacy SMA evidence is informational for auto runs; only the registry results above authorize.
    legacy_missing = (facts.get("signal") or {}).get("explanation")
    snapshot["missing"] = [m for m in snapshot["missing"] if m not in ("both completed-candle SMAs", legacy_missing)]
    cfg = _symbol_cfg(cfg, selection=selection, interval=interval or None, strategy=fired[0] if fired else None)
    _finish_enrich(db_path, snapshot, cfg, record, crossover, options=options, level=level, basis=basis, live=live,
                   held=held, exit_position=decision.get("position"))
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

def _daily_portfolio_bars(reader, symbols, opened, closed):
    """Bounded cached Schwab history. Use the actual exchange close as each bar's availability time."""
    out = {}
    for symbol in symbols:
        rows = reader.execute(
            """SELECT ts_ms,open,high,low,close,volume FROM history_bars
               WHERE symbol=? AND interval='1d' AND source='schwab' AND session='regular' AND ts_ms<=?
               ORDER BY ts_ms DESC LIMIT 263""", (symbol, risk_rules.to_ms(closed)),
        ).fetchall()
        bars = {}
        for row in rows:
            day = risk_rules.to_eastern(datetime.fromtimestamp(row["ts_ms"] / 1000, UTC)).date()
            session = session_bounds(day)
            if session and session[1] <= closed:
                bars.setdefault(session[1], dict(row, timestamp=stamp(session[1])))
        if closed not in bars:
            minutes = [item["candle"] for item in completed_minutes(reader, symbol, opened, closed)]
            session_minutes = (closed - opened) / timedelta(minutes=1)
            if (len(minutes) >= .90 * session_minutes
                    and datetime.fromisoformat(minutes[0]["timestamp"]) <= opened + timedelta(minutes=5)
                    and datetime.fromisoformat(minutes[-1]["timestamp"]) >= closed - timedelta(minutes=5)):
                bars[closed] = dict(timestamp=stamp(closed), open=minutes[0]["open"], close=minutes[-1]["close"],
                                    high=max(b["high"] for b in minutes), low=min(b["low"] for b in minutes))
        if bars:
            out[symbol] = [bars[at] for at in sorted(bars)]
    return out


def _multi_adverse(db_path, reader, run_id, symbol, now, opened=None):
    if not news_watch.covers(reader, run_id):
        return False
    watched = news_watch.status(symbol, "long", opened or stamp(now - timedelta(days=1)), now)
    if watched and watched["state"] == "active" and watched["material"] and watched["effect"] == "adverse":
        return True
    try:
        from .news_store import latest_verdict
    except ModuleNotFoundError as error:
        if error.name != f"{__package__}.news_store":
            raise
        return False
    verdict = latest_verdict(db_path, symbol, as_of_utc=now)
    if not verdict or verdict["verdict"] != "adverse" or verdict["materiality"] != "material":
        return False
    judged = datetime.fromisoformat(verdict["as_of_utc"])
    return ((opened is None or judged >= datetime.fromisoformat(opened)) and
            (verdict.get("context") or {}).get("side") in (None, "long") and
            now - judged <= timedelta(seconds=news_watch.ACT_SECONDS))


def _live_multi_positions(reader, run):
    rows, positions = {}, {}
    for row in reader.execute(
        """SELECT p.*,t.sleeve,t.min_hold_until FROM automation_positions p
           JOIN position_theses t ON t.position_id=p.id WHERE p.run=? AND p.status='open'""", (run["id"],),
    ):
        symbol = row["symbol"]
        rows[symbol] = dict(row)
        state = (json.loads(row["exit_state"]) if row["exit_state"] else {}).get("state") or {}
        positions[symbol] = dict(
            quantity=row["quantity"], entry_price=float(row["entry_price"]), stop_price=state.get("stop"),
            high_water=state.get("high_water"), initial_risk=state.get("initial_risk_per_unit"),
            scaled_out=bool(state.get("scaled_levels_done")), break_even_active=bool(state.get("breakeven_done")),
            opened_at=row["opened_at"], sleeve=row["sleeve"], min_hold_until=row["min_hold_until"],
            multiplier=100 if row["instrument"] == "option" else 1,
        )
    return rows, positions


def _multi_run_still_valid(connection, run_id, version, cutoff, now):
    """Recheck run state, floor, settings version and decision age before claiming a Multi-Sleeve action."""
    from . import standing
    current = _run(connection, run_id)
    return (
        bool(current["enabled"])
        and not paused(current)
        and stamp(cutoff) > run_floor(current)
        and standing.settings(connection, run_id)[0] == version
        and now - cutoff < MAX_DECISION_AGE
    )


def run_multi_sleeve(db_path, run, now, opened, closed, cutoff):
    """Read completed daily history once, then issue bounded proposals through the existing paper guards."""
    from . import standing
    candle = opened.strftime("%Y-%m-%dT%H:%M:%SZ")
    marker = MULTI_SLEEVE_STRATEGY + "-allocation"
    book, run_id = run["book"], run["id"]
    with _reader(db_path) as reader:
        latest = _run(reader, run_id)
        # Multi-Sleeve allocates at the session open (cutoff = bounds[0]) from prior completed daily closes.
        # A run started or resumed before today's open must evaluate at today's open rather than skipping a day.
        if not latest["enabled"] or paused(latest) or stamp(cutoff) <= run_floor(latest):
            return []
        cfg = _settings(reader, run_id)
        if cfg.get("horizon") != MULTI_SLEEVE or reader.execute(
                "SELECT 1 FROM paper_automation_jobs WHERE book=? AND strategy=? AND symbol=? AND interval='1d' AND candle=?",
                (book, marker, run["symbol"], candle)).fetchone():
            return []
        if standing.armed(reader) and not reader.execute(
                "SELECT 1 FROM standing_run_days WHERE run=? AND session=?", (run_id, standing._day(now))).fetchone():
            return []
        version = standing.settings(reader, run_id)[0]
        level = risk_level(reader, book)
        link = venues.linked(reader, book)
        basis = _remote_basis(json.loads(link["snapshot"])) if link else portfolio_equity(reader, book)
        if not basis:
            return []
        risk_dollars = _book_stop_risk(reader, book)
        rows, positions = _live_multi_positions(reader, run)
        config = multi_sleeve.resolve_config(level, dict(cfg["risk_overrides"],
            multi_day_options_sleeve=cfg["multi_day_options_sleeve"],
            ai_target_advisor_enabled=cfg["ai_target_advisor_enabled"]))
        symbols = set(run["symbols"]) | rows.keys()
        references = {"SPY", *universe.SECTOR_ETFS, *config.defensive_etfs}
        bars = _daily_portfolio_bars(reader, sorted(symbols | references), opened, closed)
        expected_close = stamp(closed)
        fresh_bars = {s: series for s, series in bars.items() if series and series[-1]["timestamp"] == expected_close}
        spy_fresh = "SPY" in fresh_bars
        # Gate both entry candidates and reference inputs (SPY regime, defensive ETFs) on the expected prior close.
        eligible = (symbols & fresh_bars.keys()) if spy_fresh else set()
        if not spy_fresh or (not eligible and not rows):
            # Cold or incomplete history: do not permanently mark this open evaluated so a later pass inside
            # the opening window can still run once bars finish syncing.
            return []
        events = {s: multi_sleeve.read_event_status(s, now, db_path=db_path,
                  window_trading_days=config.blackout_trading_days) for s in sorted(eligible | rows.keys())}
        adverse = {s: {} for s in sorted(eligible | rows.keys()) if _multi_adverse(db_path, reader, run_id, s, now,
                   (rows.get(s) or {}).get("opened_at"))}

    # The live exit engine already protects prices in real time. Daily allocation uses the book-wide stop
    # exposure for sizing and the position theses for rank/reversion decisions.
    # Premiums have no daily equity bars or equity-share stops, so count them in book risk and handle their
    # protective exits through the option monitor.
    stock_positions = {s: p for s, p in positions.items() if p["multiplier"] == 1}
    marked_stop_risk = sum(risk_rules.open_stop_risk(s, p["quantity"],
                           bars[s][-1]["close"] if s in bars else p["entry_price"], p["stop_price"])
                           for s, p in stock_positions.items())
    equity = float(basis["equity"])
    allocation = multi_sleeve._allocate(
        now, fresh_bars, equity=equity, cash=float(basis["cash"]), open_positions=stock_positions,
        working_buy_risk=max(0, risk_dollars - marked_stop_risk) if math.isfinite(risk_dollars) else equity,
        config=config, event_statuses=events, adverse_news=adverse, entry_symbols=eligible - (rows.keys() - stock_positions.keys()),
    )
    defensive = allocation["defensive_allocation"]
    held_defensive_stale = any(s in rows and s not in fresh_bars for s in config.defensive_etfs)
    if held_defensive_stale:
        allocation["exits"] = [a for a in allocation["exits"] if a.get("reason") != "defensive_rebalance"]
    if defensive and not held_defensive_stale and defensive["symbol"] in fresh_bars:
        symbol = defensive["symbol"]
        held = rows.get(symbol)
        difference = defensive["quantity"] - (held["quantity"] if held else 0)
        if held and difference < 0:
            allocation["exits"].append(dict(symbol=symbol, reason="defensive_rebalance", quantity=-difference))
        elif not held and difference > 0 and symbol in run["symbols"]:
            allocation["entries"].append(dict(
                defensive, sleeve="defensive", event_status="etf_exempt",
                thesis={"regime": allocation["macro_regime"]["label"], "sleeve": "defensive"}))
    result = []
    aborted = False
    exit_guard = lambda c: _multi_run_still_valid(c, run_id, version, cutoff, datetime.now(UTC))
    for action in allocation["exits"]:
        row = rows[action["symbol"]]
        if action["reason"] not in ("momentum_rank_exit", "mean_reversion_target", "defensive_rebalance"):
            continue
        if action["reason"] == "mean_reversion_target" and action.get("price") != fresh_bars[action["symbol"]][-1]["close"]:
            continue   # The intrabar target is handled by the executable-price monitor.
        if _chase(row) and action["reason"] != "defensive_rebalance":
            continue
        decision = risk_rules.ExitDecision("exit", action["reason"], None, row["high_water"])
        status = _route_exit(db_path, row, decision, {}, venues.submit, now, quantity=action["quantity"],
                             guard=exit_guard)
        if status == "outside_run":
            aborted = True
            break
        result.append((run_id, row["symbol"], candle, status or "exit_unavailable"))
    if not aborted:
        for entry in allocation["entries"]:
            status = _submit_multi_entry(db_path, run, cfg, level, entry, candle, cutoff, version, now)
            result.append((run_id, entry["symbol"], candle, status))
            if status == "outside_run":
                aborted = True
                break
    updated_atr = {rows[symbol]["id"]: atr for symbol in stock_positions.keys() & eligible
                   if stock_positions[symbol]["sleeve"] != "defensive" and (atr := multi_sleeve._atr(fresh_bars[symbol]))}
    with transaction(db_path) as connection:
        for position_id, atr in updated_atr.items():
            connection.execute(
                """UPDATE automation_positions SET exit_state=json_set(exit_state,'$.atr',?)
                   WHERE id=? AND status='open' AND exit_state IS NOT NULL AND
                         json_extract(exit_state,'$.atr') IS NOT ?""", (atr, position_id, atr))
        if not aborted or result:
            connection.execute(
                """INSERT OR IGNORE INTO paper_automation_jobs
                   (id,run_id,book,symbol,interval,strategy,candle,cutoff,status,reason,settings_version)
                   VALUES (?,?,?,?,'1d',?,?,?,'no_order',?,?)""",
                (str(uuid4()), run_id, book, run["symbol"], marker, candle, stamp(cutoff),
                 f"Daily Multi-Sleeve allocation evaluated {len(eligible)} symbols ({allocation['macro_regime']['label']}).",
                 version),
            )
    return result


def _submit_multi_entry(db_path, run, cfg, level, entry, candle, cutoff, version, now):
    symbol, book = entry["symbol"], run["book"]
    _warm_returns(db_path, book, symbol)
    job_id, sid = str(uuid4()), str(uuid4())
    settings = effective_risk(cfg["risk_overrides"], level)
    entry = dict(entry, min_hold_hours=settings["min_hold_hours"])
    facts = dict(symbol=symbol, interval="1d", candle_timestamp=candle, close=entry["entry_price"],
                 market_data="recorded", market_source="Schwab", account={"book": book},
                 multi_sleeve_entry=entry)
    _freeze_entry_policy(facts, cfg)
    option_plan = None
    if cfg["multi_day_options_sleeve"] and entry["sleeve"] == "momentum":
        from .schwab import SchwabError
        from .webull import WebullError
        account = option_strategy.account(db_path, book, symbol)
        view = dict(facts, account=account, sma={"crossover": "up"}, horizon=MULTI_SLEEVE,
                    multi_day_options_sleeve=True, option_expiry_cutoff="day_before",
                    risk_pct=min(risk_rules.RISK_PCT[level], settings["risk_pct"]),
                    max_contracts=settings["max_contracts"] or None,
                    max_position_pct=min(cfg["max_position_pct"], settings["max_position_pct"],
                                         risk_rules.risk_profile(level).max_position_pct_cap))
        try:
            option_plan = option_strategy.candidate(db_path, view, now)
        except (ValueError, OSError, SchwabError, WebullError):
            option_plan = {"reason": "No eligible experimental option quote was available."}
        if option_plan.get("action") == "buy":
            facts.update(option_plan=option_plan)
        else:
            option_plan = None
    snapshot = dict(id=sid, facts=facts, candles=[], indicators={}, missing=[], replay=None)
    routed = False
    with transaction(db_path) as connection:
        if not _multi_run_still_valid(connection, run["id"], version, cutoff, datetime.now(UTC)):
            return "outside_run"
        if not connection.execute(
            """INSERT OR IGNORE INTO paper_automation_jobs
               (id,run_id,book,symbol,interval,strategy,candle,cutoff,status,settings_version)
               VALUES (?,?,?,?,'1d',?,?,?,'preparing',?)""",
            (job_id, run["id"], book, symbol, MULTI_SLEEVE_STRATEGY, candle, stamp(cutoff), version),
        ).rowcount:
            return "already_handled"
        job = _job(connection, run["id"], job_id)
        refusal = _entry_refusal(connection, book, symbol, job=job) or _overnight_refusal(cfg)
        if refusal:
            _skip(connection, job_id, refusal, "no_order")
            return "no_order"
        if option_plan:
            quantity = option_plan["quantity"]
            refusal = _position_size_refusal(connection, book, option_plan["limit"], quantity, option=True)
            code, instrument = option_plan["code"], "option"
        else:
            adjusted, quantity, refusal = _at_the_open(connection, job, facts, entry["quantity"])
            facts.update(adjusted)
            if quantity:
                quantity, protected = _live_stock_entry(connection, symbol, snapshot, cfg, level)
                if not quantity:
                    refusal = protected
            code, instrument = symbol, "stock"
        if refusal or not quantity:
            _skip(connection, job_id, refusal or "No quantity within portfolio risk limits.", "no_order")
            return "no_order"
        facts["allowed_order"] = dict(action="buy", code=code, instrument=instrument, max_quantity=quantity, position_id=None)
        connection.execute("INSERT INTO decision_snapshots VALUES (?,?)", (sid, json.dumps(snapshot)))
        connection.execute("UPDATE paper_automation_jobs SET snapshot_id=? WHERE id=?", (sid, job_id))
        if option_plan or venues.linked(connection, book):
            connection.execute("UPDATE paper_automation_jobs SET status='routing' WHERE id=?", (job_id,))
            routed = True
        else:
            order = submit_order(connection, book, symbol, "buy", job_id, quantity, None, **_opening_limit(job, facts))
            if order["status"] != "pending":
                _skip(connection, job_id, order["reason"] or "Paper order rejected.")
                return "skipped"
            connection.execute("UPDATE paper_automation_jobs SET status='pending',order_id=? WHERE id=?",
                               (order["id"], job_id))
            _insert_position(connection, run, job, code=symbol, instrument="stock", venue="local", quantity=quantity,
                             entry_price=facts["close"], plan=protected["plan"], sizing=protected["sizing"],
                             gates=protected["gates"], order_id=order["id"], exit_state=protected["exit_state"])
    if routed:
        _route_saved_order(db_path, run["id"], job_id, (facts, "buy", quantity, None), "Multi-Sleeve")
        with _reader(db_path) as connection:
            return _job(connection, run["id"], job_id)["status"]
    return "pending"


def _managed(connection, run_id, symbol):
    """True while the exit engine owns a position on ``symbol`` in this run, so no new entry opens on it. ``error``
    (exit failed MAX_EXIT_ATTEMPTS times) stays owned: the exit engine retries it every ERROR_RETRY_SECONDS."""
    return connection.execute(
        "SELECT 1 FROM automation_positions WHERE run=? AND symbol=? AND status IN ('pending','open','exiting','error','unresolved_exit')",
        (run_id, symbol)).fetchone() is not None


def _book_entry_position(connection, book, symbol):
    return connection.execute(
        "SELECT 1 FROM automation_positions WHERE book=? AND symbol=? AND status IN ('pending','open','exiting','error','unresolved_exit')",
        (book, symbol)).fetchone()


# Daily returns per (database, symbol): {key: (Eastern day, {date: return} or None when too thin, monotonic read time)}.
# One assignment per symbol publishes the whole result, so a reader never sees a read without its outcome (AC4-2).
# Bounded by _RETURNS_MAX.
_RETURNS = {}
_RETURNS_MAX = 512
_RETURNS_LOCK = threading.Lock()   # AC5-2: publishing compares with the current entry; readers take one .get()
_RETURNS_GENERATION = 0            # AC6-1: raised on every eviction, so a thin read from before one is not published
# AS2-2: the cluster check inside the write lock trusts a thin result only this long; a series is good for its day.
RETURNS_READ_FRESH_SECONDS = 600


def _database_name(connection):
    return next((row[2] for row in connection.execute("PRAGMA database_list") if row[1] == "main"), "")


@lru_cache(maxsize=4)
def _recent_sessions(day):
    """The last CLUSTER_LOOKBACK_DAYS + 1 regular sessions before ``day``, oldest first (exchange calendar)."""
    out = []
    for _ in range(2 * ticker_ranking.CLUSTER_LOOKBACK_DAYS):
        day -= timedelta(days=1)
        if session_bounds(day):
            out.append(day)
            if len(out) > ticker_ranking.CLUSTER_LOOKBACK_DAYS:
                break
    return out[::-1]


def _daily_returns(connection, symbols, now):
    """{symbol: {date: daily return}} from stored completed daily bars, for the overlap and cluster checks.

    Only returns from one session to the next inside the last CLUSTER_LOOKBACK_DAYS sessions: an old series has none and
    a gap leaves out both days, so two symbols are always compared over the same periods. One bounded indexed read per
    symbol and day, then memory only (inside a write lock use ``_cached_returns``). Symbols without enough returns are
    left out and read again next time, so a later download is picked up."""
    if not venues.exists(connection, "history_bars"):
        return {}
    global _RETURNS_GENERATION
    midnight = risk_rules.to_eastern(now).replace(hour=0, minute=0, second=0, microsecond=0)
    database = _database_name(connection)
    out = {}
    for symbol in symbols:
        key = (database, symbol)
        cached = _RETURNS.get(key)
        if cached and cached[0] == midnight.date() and cached[1] is not None:
            out[symbol] = cached[1]
            continue
        generation = _RETURNS_GENERATION
        sessions = _recent_sessions(midnight.date())
        since = midnight - timedelta(days=(midnight.date() - sessions[0]).days + 1) if sessions else midnight
        rows = connection.execute(
            """SELECT ts_ms, close FROM history_bars WHERE symbol=? AND interval='1d' AND source='schwab'
               AND ts_ms>=? AND ts_ms<? ORDER BY ts_ms DESC LIMIT ?""",
            (symbol, int(since.timestamp() * 1000), int(midnight.timestamp() * 1000), len(sessions) + 5)).fetchall()
        closes = {risk_rules.to_eastern(datetime.fromtimestamp(ts / 1000, UTC)).date(): close
                  for ts, close in rows if close and close > 0}
        series = {after.isoformat(): closes[after] / closes[before] - 1 for before, after in zip(sessions, sessions[1:])
                  if before in closes and after in closes}
        thin = len(series) < ticker_ranking.MIN_CORRELATION_POINTS
        with _RETURNS_LOCK:
            current = _RETURNS.get(key)
            if thin and current and current[0] == midnight.date() and current[1] is not None:
                # AC5-2: an older read that found too little must not replace a series a later read published today.
                out[symbol] = current[1]
                continue
            if thin and generation != _RETURNS_GENERATION:
                # AC6-1: the cache was cleared during this read, perhaps evicting a newer full series for this symbol.
                # Leave it unread (the entry check fails closed) until a fresh read decides.
                continue
            if len(_RETURNS) >= _RETURNS_MAX:
                _RETURNS.clear()      # an evicted symbol has no entry, so the entry check treats it as unread
                _RETURNS_GENERATION += 1
            _RETURNS[key] = (midnight.date(), None if thin else series, _time.monotonic())
        if not thin:
            out[symbol] = series
    return out


def _cached_returns(connection, symbols, now):
    """For the entry check inside the write lock: (returns, unread) from one look at each symbol's cache entry, never
    touching history. ``unread`` (AS2-2) lists symbols with neither today's series nor a recent thin read; judging them
    on the curated groups alone could admit a third correlated position."""
    if not venues.exists(connection, "history_bars"):
        return {}, []
    day = risk_rules.to_eastern(now).date()
    database = _database_name(connection)
    fresh = _time.monotonic() - RETURNS_READ_FRESH_SECONDS
    returns, unread = {}, []
    for symbol in symbols:
        entry = _RETURNS.get((database, symbol))       # one read: day, outcome and read time are published together
        if entry and entry[0] == day and entry[1] is not None:
            returns[symbol] = entry[1]
        elif not (entry and entry[0] == day and entry[2] >= fresh):
            unread.append(symbol)
    return returns, unread


def _warm_returns(db_path, book, symbol):
    """Read the daily history the entry check correlates, on its own reader before the write transaction. Advisory:
    a symbol that is missing there falls back to the curated groups."""
    try:
        with _reader(db_path) as connection:
            codes = _held_codes(connection, book)
            if codes and len(codes) < _position_limit(connection, book):
                _daily_returns(connection, sorted({_underlying(code) for code in codes} | {symbol}), datetime.now(UTC))
    except sqlite3.Error:
        pass


def _last_exit(connection, book, symbol, now):
    """When this portfolio last closed an automated position on ``symbol`` in the past week (longer than any signal
    bar plus a holiday weekend), else None. ``closed_at`` is when the exit filled or was reconciled; ``exit_at`` is only
    its submission, which can be minutes earlier. Bounded read of the (book, closed_at) index."""
    row = connection.execute(
        """SELECT MAX(closed_at) FROM automation_positions
           WHERE book=? AND closed_at>? AND symbol=? AND status='closed'""",
        (book, stamp(now - timedelta(days=7)), symbol)).fetchone()
    return datetime.fromisoformat(row[0]) if row and row[0] else None


def _cooldown_refusal(connection, book, symbol, job):
    """C13: no re-entry until one full bar of the entry timeframe has started and completed after the exit, and at
    least risk.REENTRY_COOLDOWN has passed (or the active high-risk intraday tier's shorter cooldown)."""
    exited = _last_exit(connection, book, symbol, datetime.now(UTC)) if job is not None else None
    if exited is None:
        return None
    started = datetime.fromisoformat(job["candle"].replace("Z", "+00:00"))
    ended = datetime.fromisoformat(job["cutoff"])
    hr = _active_high_risk_config(connection, book)
    if hr is not None:
        cooldown = timedelta(minutes=hr.reentry_cooldown_minutes)
        if started >= exited and ended - exited >= cooldown:
            return None
        return (f"{symbol} was exited at {risk_rules.to_eastern(exited):%H:%M} ET. A new entry waits for one full "
                f"{job['interval']} bar after the exit and at least {hr.reentry_cooldown_minutes} minute"
                f"{'' if hr.reentry_cooldown_minutes == 1 else 's'}.")
    if risk_rules.reentry_ready(exited, started, ended):
        return None
    return (f"{symbol} was exited at {risk_rules.to_eastern(exited):%H:%M} ET. A new entry waits for one full "
            f"{job['interval']} bar after the exit and at least "
            f"{int(risk_rules.REENTRY_COOLDOWN.total_seconds() // 60)} minutes.")


MAX_OPEN_POSITIONS = 5
MAX_POSITION_PCT = Decimal("0.20")


def _underlying(code):
    try:
        return option_chain.contract(code)["underlying"]
    except ValueError:
        return str(code).upper()


def _held_codes(connection, book):
    """Every instrument this portfolio holds or has reserved: a stock symbol or an option contract code, once each
    however many records (managed position, ticket, ledger, broker snapshot) report it."""
    codes = {row[0] for row in connection.execute(
        """SELECT code FROM automation_positions WHERE book=? AND status IN ('pending','open','exiting','error','unresolved_exit')""",
        (book,))}
    codes.update(row[0] for row in connection.execute(
        """SELECT code FROM tickets WHERE book=? AND job IS NOT NULL AND side='BUY'
           AND status NOT IN ('filled','cancelled','canceled','rejected','expired','failed')""", (book,)))
    link = venues.linked(connection, book)
    if link:
        remote = json.loads(link["snapshot"])
        codes.update(p["symbol"] for p in remote.get("position_details", ()) if float(p["shares"]) > 0)
        # Include broker BUYs placed outside this engine when the snapshot can identify their side.
        codes.update(o["code"] for o in remote.get("broker_orders", ())
                     if o["side"] == "BUY" and venues.order_outcome(o).kind == "working")
    else:
        codes.update(p["symbol"] for p in paper_holdings(connection, book) if p["shares"] > 0)
        codes.update(row[0] for row in connection.execute("SELECT code FROM contracts WHERE book=? AND qty>0", (book,)))
    return {str(code).upper() for code in codes}


def _position_limit(connection, book):
    from . import standing
    hr = _active_high_risk_config(connection, book)
    if hr is not None:
        return min(standing.portfolio_setting(connection, book, "max_positions", hr.max_positions), hr.max_positions)
    rp = risk_rules.risk_profile(risk_level(connection, book) if venues.exists(connection, "paper_risk") else "balanced")
    return min(standing.portfolio_setting(connection, book, "max_positions", MAX_OPEN_POSITIONS), rp.max_positions_cap)


def _active_high_risk_state(connection, book):
    if not venues.exists(connection, "automation_run_settings"):
        return None, None
    active = connection.execute(
        """SELECT r.id FROM paper_automation_runs r JOIN automation_run_settings s ON s.run=r.id
           WHERE r.book=? AND r.enabled=1 AND r.replay_start IS NULL AND s.mode='legacy' AND s.strategy=?""",
        (book, HIGH_RISK_INTRADAY_STRATEGY),
    ).fetchone()
    if not active:
        return None, None
    cfg = _settings(connection, active[0])
    if not cfg:
        return None, None
    return legacy_intraday.resolve_config(cfg.get("params")), cfg


def _active_high_risk_config(connection, book):
    return _active_high_risk_state(connection, book)[0]


def _active_multi_config(connection, book):
    if not venues.exists(connection, "position_theses"):
        return None
    active = connection.execute(
        """SELECT r.id FROM paper_automation_runs r JOIN automation_run_settings s ON s.run=r.id
           WHERE r.book=? AND r.enabled=1 AND r.replay_start IS NULL AND s.mode='active' AND s.horizon=?""",
        (book, MULTI_SLEEVE),
    ).fetchone()
    if not active:
        return None
    cfg = _settings(connection, active[0])
    return multi_sleeve.resolve_config(risk_level(connection, book), cfg["risk_overrides"])


def _book_stop_risk(connection, book):
    """Mark current positions and open buys. A reservation and its ticket are one exposure."""
    link = venues.linked(connection, book)
    remote = json.loads(link["snapshot"]) if link else {}
    marked, lots = {}, {}
    if link:
        for row in remote.get("position_details", ()):
            quantity = risk_rules._num(row.get("shares")) or 0
            if quantity > 0:
                multiplier = 100 if row.get("instrument") == "OPTION" else 1
                mark = risk_rules._num(row.get("value"))
                if mark is None:
                    mark = risk_rules._num(row.get("basis")) or 0
                lots[row["symbol"]] = (quantity, mark / (quantity * multiplier), multiplier)
    else:
        for row in paper_holdings(connection, book):
            quantity = row["shares"]
            if quantity:
                trade = _last_trade(connection, row["symbol"])
                mark = float(trade["price"]) if trade else float(row["cost_basis"]) / quantity
                lots[row["symbol"]] = (quantity, mark, 1)
        for code, quantity, mark, basis in connection.execute(
                "SELECT code,qty,mark,basis FROM contracts WHERE book=? AND qty>0", (book,)):
            lots[code] = (quantity, float(mark) if mark is not None else float(basis) / (100 * quantity), 100)
    total = 0.0
    order_ids, refs = set(), set()
    for row in connection.execute(
        """SELECT * FROM automation_positions WHERE book=?
           AND status IN ('pending','open','exiting','error','unresolved_exit')""", (book,),
    ):
        code, quantity = row["code"], row["quantity"]
        multiplier = 100 if row["instrument"] == "option" else 1
        sizing = json.loads(row["sizing"])
        state = (json.loads(row["exit_state"]) if row["exit_state"] else {}).get("state") or {}
        stop = state.get("stop") if state else json.loads(row["exit_plan"]).get("stop_loss")
        price = float(row["entry_price"])
        if multiplier == 100 and sizing.get("risk_basis") == "full_premium":
            stop = None
        if row["status"] != "pending":
            marked[code] = marked.get(code, 0) + quantity
            price = max(price, lots.get(code, (0, price, multiplier))[1]) if (
                multiplier == 100 and sizing.get("risk_basis") == "full_premium"
            ) else lots.get(code, (0, price, multiplier))[1]
        total += risk_rules.open_stop_risk(code, quantity, price, stop, multiplier=multiplier)
        order_ids.add(row["entry_order"])
        refs.add(row["entry_ref"])
    for code, (quantity, price, multiplier) in lots.items():
        total += risk_rules.open_stop_risk(code, quantity - marked.get(code, 0), price, None, multiplier=multiplier)
    for order in connection.execute(
        """SELECT id,symbol,quantity,trigger_price FROM paper_orders
           WHERE account_id=? AND status='pending' AND side='buy'""", (book,),
    ):
        if order["id"] not in order_ids and order["symbol"] not in risk_rules.STOP_RISK_EXEMPT:
            trade = _last_trade(connection, order["symbol"])
            price = risk_rules._num(order["trigger_price"]) or (float(trade["price"]) if trade else None)
            if not price or not order["quantity"]:
                return float("inf")
            total += risk_rules.open_stop_risk(order["symbol"], order["quantity"], price, None)
    for order in remote.get("broker_orders", ()):
        if order.get("side") != "BUY" or venues.order_outcome(order).kind != "working":
            continue
        code = order["code"]
        multiplier = 100 if _underlying(code) != code else 1
        quantity = risk_rules._num(order.get("qty"))
        price = risk_rules._num(order.get("limit")) or risk_rules._num(order.get("price"))
        if order.get("ref") in refs:
            owned = connection.execute("SELECT status,entry_price,quantity,sizing FROM automation_positions "
                                       "WHERE book=? AND entry_ref=?", (book, order["ref"])).fetchone()
            if owned and owned["status"] == "pending":
                continue
            if owned and quantity is not None:
                quantity -= json.loads(owned["sizing"]).get("entry_filled_qty") or owned["quantity"]
                price = price or float(owned["entry_price"])
        if quantity is None or price is None:
            return float("inf")
        total += risk_rules.open_stop_risk(code, quantity, price, None, multiplier=multiplier)
    return total


def multi_fill_refusal(connection, book, job):
    """A pending local order already reserves its stop exposure. Recheck total risk before its fill."""
    if job is None or job["status"] != "pending":
        return None
    config = _active_multi_config(connection, book)
    if config is not None:
        if job["symbol"] in risk_rules.STOP_RISK_EXEMPT:
            return None
        equity = risk_rules._num((portfolio_equity(connection, book) or {}).get("equity"))
        if not equity or _book_stop_risk(connection, book) > equity * config.max_open_stop_risk:
            return "The portfolio's open and working stop risk exceeds its cap."
        return None
    hr = _active_high_risk_config(connection, book)
    if hr is not None:
        equity = risk_rules._num((portfolio_equity(connection, book) or {}).get("equity"))
        if not equity or _book_stop_risk(connection, book) > equity * hr.max_open_stop_risk:
            return "The portfolio's open and working stop risk exceeds its high-risk cap."
    return None


def _entry_refusal(connection, book, symbol, *, job=None):
    """Read the shared book/ticker fence in the same write transaction that reserves the entry. The correlation checks
    use only the daily returns _warm_returns already read; no history is read under the lock."""
    from . import standing
    refusal = venues.lost_order_refusal(connection, book)
    if refusal:
        return refusal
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
    if not venues.linked(connection, book):
        shares = position(connection, book, symbol)
        if shares and int(shares["shares"]) > 0:
            return "This portfolio already holds shares on this ticker."
        for row in connection.execute("SELECT code FROM contracts WHERE book=? AND qty>0", (book,)):
            if option_chain.contract(row["code"])["underlying"] == symbol:
                return "This portfolio already holds a contract on this ticker."
    codes = _held_codes(connection, book)
    limit = _position_limit(connection, book)
    if len(codes) >= limit:
        return f"This portfolio has reached its {limit}-position cap (including reserved entries)."
    refusal = _cooldown_refusal(connection, book, symbol, job)
    if refusal or not codes:
        return refusal
    held = [_underlying(code) for code in codes]
    symbols = sorted({*held, symbol})
    returns, unread = _cached_returns(connection, symbols, datetime.now(UTC))
    hr = _active_high_risk_config(connection, book)
    cluster_cap = hr.cluster_cap if hr is not None else ticker_ranking.MAX_PER_CLUSTER
    overlap = (ticker_ranking.overlap_with_held(symbol, held, return_series=returns)
               or ticker_ranking.cluster_refusal(symbol, held, returns, max_per_cluster=cluster_cap))
    if overlap:
        return overlap["reason"]
    if unread:
        # AS2-2: the holdings changed after the warm-up read (or it failed). Admitting on the curated groups alone could
        # let in a third correlated position, so refuse; the next signal warms the new holdings first.
        return ("The portfolio's holdings changed while this entry was checked, so their correlation could not be "
                "confirmed. The entry was skipped and can qualify again on a later bar.")
    return None


def _effective_max_position_pct(connection, book, level=None):
    """Shared effective position notional cap: tightest of standing portfolio cap and risk-profile cap."""
    from . import standing
    hr, hr_cfg = _active_high_risk_state(connection, book)
    if hr is not None:
        standing_cap = Decimal(str(standing.portfolio_setting(connection, book, "max_position_pct", hr.max_position_pct)))
        cap = min(standing_cap, Decimal(str(hr.max_position_pct)))
        overrides = (hr_cfg or {}).get("risk_overrides") or {}
        if "max_position_pct" in overrides:
            cap = min(cap, Decimal(str(overrides["max_position_pct"])))
        return cap
    standing_cap = Decimal(str(standing.portfolio_setting(connection, book, "max_position_pct", MAX_POSITION_PCT)))
    resolved_level = level if level is not None else (
        risk_level(connection, book) if venues.exists(connection, "paper_risk") else "balanced"
    )
    rp_cap = Decimal(str(risk_rules.risk_profile(resolved_level).max_position_pct_cap))
    return min(standing_cap, rp_cap)


def _cap_live_position(cfg, level):
    overrides = cfg["risk_overrides"]
    if cfg.get("strategy") == HIGH_RISK_INTRADAY_STRATEGY:
        o, _hr = _high_risk_sizing_settings(cfg, None, level)
        return dict(cfg, max_position_pct=o["max_position_pct"], size_with_friction=True)
    rp = risk_rules.risk_profile(level)
    cap = min(effective_risk(overrides, level)["max_position_pct"],
              cfg.get("max_position_pct", float(MAX_POSITION_PCT)),
              rp.max_position_pct_cap)
    # Live orders pay half the spread and slippage, so the cash and position caps are sized on that price.
    return dict(cfg, risk_overrides=dict(overrides, max_position_pct=cap), size_with_friction=True)


def high_risk_fill_refusal(connection, book, order, job, observation, clock, price):
    """Revalidate Level 1 quote, refreshed capacity/overlap (excluding this pending order), and current-equity
    per-trade & aggregate stop risk before filling a pending local high-risk intraday stock BUY."""
    hr = _active_high_risk_config(connection, book)
    if hr is None or order is None or order["side"] != "buy":
        return None
    # 1. Revalidate Level 1 quote on the executing observation (fail closed).
    try:
        row = connection.execute("SELECT source_message_json FROM observations WHERE id=?",
                                 (observation["id"],)).fetchone() if observation else None
        quote = json.loads(row[0]) if row else None
        if not isinstance(quote, dict):
            return "Stock fill blocked by the Level 1 quote gate: missing Level 1 quote."
        horizon = exits.horizon_for_interval(job["interval"]) if job and job["interval"] else None
        gate = risk_rules.entry_gates(quote, now=clock, limits=risk_rules.stock_limits_for(horizon))
        if not gate.ok:
            detail = "; ".join(str(r.message) for r in gate.reasons)
            return f"Stock fill blocked by the Level 1 quote gate: {detail}"[:400]
    except Exception as error:
        return f"Stock fill blocked by the Level 1 quote gate ({type(error).__name__})."

    # 2. Refreshed capacity, duplicate, overlap, and cluster check excluding this pending order itself.
    symbol = str(order["symbol"]).upper()
    other_codes = {row[0] for row in connection.execute(
        """SELECT code FROM automation_positions WHERE book=? AND COALESCE(entry_order, '') != ?
           AND status IN ('pending','open','exiting','error','unresolved_exit')""",
        (book, order["id"]),
    )}
    other_codes.update(row[0] for row in connection.execute(
        """SELECT code FROM tickets WHERE book=? AND job IS NOT NULL AND side='BUY'
           AND status NOT IN ('filled','cancelled','canceled','rejected','expired','failed')""",
        (book,),
    ))
    other_codes.update(p["symbol"] for p in paper_holdings(connection, book) if p["shares"] > 0)
    other_codes.update(row[0] for row in connection.execute("SELECT code FROM contracts WHERE book=? AND qty>0", (book,)))
    other_codes.update(row[0] for row in connection.execute(
        "SELECT symbol FROM paper_orders WHERE account_id=? AND status='pending' AND side='buy' AND id!=?",
        (book, order["id"]),
    ))
    other_codes = {str(code).upper() for code in other_codes}
    if symbol in other_codes or any(_underlying(code) == symbol for code in other_codes):
        return "This portfolio already holds or has reserved exposure on this ticker."
    limit = _position_limit(connection, book)
    if len(other_codes) >= limit:
        return f"This portfolio has reached its {limit}-position cap (including reserved entries)."
    if other_codes:
        other_held = [_underlying(code) for code in other_codes]
        symbols = sorted({*other_held, symbol})
        returns, unread = _cached_returns(connection, symbols, clock)
        overlap = (ticker_ranking.overlap_with_held(symbol, other_held, return_series=returns)
                   or ticker_ranking.cluster_refusal(symbol, other_held, returns, max_per_cluster=hr.cluster_cap))
        if overlap:
            return overlap["reason"]
        if unread:
            return ("The portfolio's holdings changed before fill, so correlation could not be confirmed.")

    # 3. Revalidate per-trade risk and aggregate stop-risk against CURRENT equity and executing fill price.
    equity = risk_rules._num((portfolio_equity(connection, book) or {}).get("equity"))
    fill_price = risk_rules._num(price)
    if not equity or equity <= 0 or not fill_price or fill_price <= 0.01:
        return "Current portfolio equity or fill price is unavailable."
    pos = connection.execute(
        "SELECT entry_price, exit_plan, exit_state FROM automation_positions WHERE book=? AND entry_order=?",
        (book, order["id"]),
    ).fetchone()
    stop_dist = None
    if pos:
        state_data = (json.loads(pos["exit_state"]) if pos["exit_state"] else {}).get("state") or {}
        if state_data.get("initial_risk_per_unit") is not None:
            stop_dist = risk_rules._num(state_data["initial_risk_per_unit"])
        else:
            plan_data = json.loads(pos["exit_plan"]) if pos["exit_plan"] else {}
            entry_p = risk_rules._num(pos["entry_price"])
            stop_p = risk_rules._num(plan_data.get("stop_loss"))
            if entry_p and stop_p is not None:
                stop_dist = max(0.0, entry_p - stop_p)
    if stop_dist is None or stop_dist <= 0:
        stop_dist = fill_price
    rebased_dist = min(fill_price - 0.01, stop_dist)
    if rebased_dist <= 0:
        return "No valid protective stop at the executing fill price."
    snap = _snapshot(connection, job["snapshot_id"]) if job and job["snapshot_id"] else None
    hr_entry = ((snap or {}).get("facts") or {}).get("high_risk_entry") or {}
    allowed_risk_pct = min(
        float(hr_entry.get("risk_pct") or hr.risk_pct),
        hr.max_confluence_risk_pct,
        legacy_intraday.MAX_RISK_PCT,
    )
    trade_stop_risk = float(order["quantity"]) * rebased_dist
    if trade_stop_risk > equity * allowed_risk_pct + 1e-6:
        return "This order's stop risk exceeds the per-trade risk limit at current equity."
    if _book_stop_risk(connection, book) > equity * hr.max_open_stop_risk + 1e-6:
        return "The portfolio's open and working stop risk exceeds its high-risk cap."
    return None


def _small_portfolio_option_override_active(connection, book, equity, qty, plan):
    """True only when a 1-contract option entry STILL qualifies for the small-portfolio (<$6,000) override at
    current portfolio equity and the run has explicitly opted into it."""
    from . import standing
    eq = risk_rules._dec(equity)
    return bool(
        int(qty) == 1
        and eq is not None
        and Decimal("0") < eq < risk_rules.SMALL_PORTFOLIO_OPTION_THRESHOLD
        and bool(((plan or {}).get("sizing") or {}).get("small_portfolio_override"))
        and standing.portfolio_setting(connection, book, "small_portfolio_options_override", False)
    )


def _position_size_refusal(connection, book, price, qty, *, option=False, extra_stop_risk=None, max_trade_risk_pct=None):
    from . import standing
    link = venues.linked(connection, book)
    basis = json.loads(link["snapshot"]).get("value") if link else (portfolio_equity(connection, book) or {}).get("equity")
    equity = risk_rules._dec(basis)
    multiplier = risk_rules.OPTION_MULTIPLIER if option else risk_rules.STOCK_MULTIPLIER
    if equity is None or equity <= 0:
        return "Current portfolio equity is unavailable."
    if option:
        config = _active_multi_config(connection, book)
        if config and _book_stop_risk(connection, book) + float(price) * qty * 100 > (
            float(equity) * config.max_open_stop_risk
        ):
            return "This option's full premium exceeds the remaining portfolio stop-risk budget."
    if extra_stop_risk is not None:
        hr = _active_high_risk_config(connection, book)
        if hr:
            if max_trade_risk_pct is not None and float(extra_stop_risk) > float(equity) * float(max_trade_risk_pct) + 1e-6:
                return "This order's stop risk exceeds the per-trade risk limit at current equity."
            if _book_stop_risk(connection, book) + float(extra_stop_risk) > float(equity) * hr.max_open_stop_risk + 1e-6:
                return "This order's stop risk exceeds the remaining portfolio stop-risk budget."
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
    if standing.armed(connection):
        refusal = standing.stop_out_refusal(connection, job["run_id"], authorized.get("strategies", ()), datetime.now(UTC))
        if refusal:
            return refusal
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

    The rules are signal_core.stock_sizing; equity, cash and held value come from the portfolio basis or the account."""
    facts = snapshot["facts"]
    is_hr = cfg.get("strategy") == HIGH_RISK_INTRADAY_STRATEGY
    if is_hr:
        o, hr = _high_risk_sizing_settings(cfg, facts, level)
    else:
        o, hr = effective_risk(cfg["risk_overrides"], level), None
    close = float(facts["close"])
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
    friction = costs.fill_friction(facts.get("symbol") or "", close) if cfg.get("size_with_friction") else 0
    sized = signal_core.stock_sizing(bars=snapshot["candles"], candle=facts["candle_timestamp"], close=close,
                                     equity=equity, cash=cash, held_notional=held, settings=o,
                                     profile=_run_profile(cfg), level="balanced" if is_hr else level,
                                     friction=friction,
                                     max_risk_pct=legacy_intraday.MAX_RISK_PCT if is_hr else 0.05)
    sizing = dict(sized.detail, reduce_fraction=o["reduce_fraction"],
                  equity_source=basis.get("source") or "Snapshot account")
    if is_hr and hr is not None:
        sizing["risk_level"] = level
        sizing["high_risk_tier"] = hr.tier
    return sizing, sized.stop_distance, sized.trail, sized.atr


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


OPEN_HEADROOM = Decimal("0.005")


def _at_the_open(connection, job, facts, qty):
    """(facts, quantity, refusal) for a stock entry. A daily signal is acted on at the next open, so its limit and its
    position cap use the current ask, not yesterday's close. Other intervals pass through unchanged."""
    if job["interval"] != "1d" or job["cursor"] is not None:
        return facts, qty, None
    trade = _last_trade(connection, job["symbol"])
    row = connection.execute("SELECT source_message_json FROM observations WHERE id=?", (trade["id"],)).fetchone() \
        if trade else None
    ask = risk_rules._dec((json.loads(row[0]) if row else {}).get("ask") or 0)
    if not ask or ask <= 0:
        return facts, 0, "No current ask to price the daily entry."
    limit = (ask * (1 + OPEN_HEADROOM)).quantize(Decimal(".01"), rounding="ROUND_UP")
    if _position_size_refusal(connection, job["book"], limit, 1):
        qty = 0
    while qty and _position_size_refusal(connection, job["book"], limit, qty):
        qty = min(qty - 1, int(qty * Decimal("0.99")))
    if not qty:
        return facts, 0, "Risk sizing allows no shares at the opening price."
    return dict(facts, close=float(limit)), qty, None


def _opening_limit(job, facts):
    """Order terms that hold a local daily entry to the price _at_the_open checked; other intervals stay at market."""
    if job["interval"] != "1d" or job["cursor"] is not None:
        return {}
    return {"order_type": "limit", "trigger_price": str(facts["close"])}


def _resized(sizing, quantity):
    """The recorded sizing at the quantity actually ordered, when the opening price or a review reduced it."""
    was = sizing.get("quantity")
    if not was or was == quantity:
        return sizing
    share = Decimal(quantity) / Decimal(was)
    return dict(sizing, quantity=quantity, **{
        key: str((Decimal(str(sizing[key])) * share).quantize(Decimal(".01")))
        for key in ("dollars_at_risk", "max_loss", "notional") if sizing.get(key) is not None})


def _live_stock_entry(connection, symbol, snapshot, cfg, level):
    """_stock_entry for a live run, behind the policy refusals and then the Level 1 quote gate (fail closed)."""
    refusal = _overnight_refusal(cfg)
    if refusal:
        return 0, refusal
    gates, refusal = _stock_quote_gate(connection, symbol, datetime.now(UTC),
                                       interval=((snapshot or {}).get("facts") or {}).get("interval"))
    if refusal:
        return 0, refusal
    if cfg.get("horizon") == MULTI_SLEEVE:
        facts = snapshot["facts"]
        detail = facts.get("multi_sleeve_entry") or {}
        price = risk_rules._num(facts.get("close"))
        if not detail or not price:
            return 0, "No frozen portfolio allocation."
        link = venues.linked(connection, facts["account"]["book"])
        basis = json.loads(link["snapshot"]) if link else portfolio_equity(connection, facts["account"]["book"])
        equity = risk_rules._num((basis or {}).get("value" if link else "equity"))
        cash = risk_rules._num((basis or {}).get("cash"))
        if not equity or cash is None:
            return 0, "Current portfolio equity or cash is unavailable."
        book = facts["account"]["book"]
        config = multi_sleeve.resolve_config(level, cfg["risk_overrides"])
        cap = min(config.max_position_pct, float(_effective_max_position_pct(connection, book, level)))
        quantity = min(detail["quantity"], math.floor(min(cash, equity * cap) / price))
        if symbol not in risk_rules.STOP_RISK_EXEMPT:
            room = equity * config.max_open_stop_risk - _book_stop_risk(connection, book)
            if not math.isfinite(room) or room <= 0:
                return 0, "The portfolio has no remaining stop-risk budget."
            entry_risk_pct = effective_risk(cfg["risk_overrides"], level)["risk_pct"]
            budget = min(room, equity * min(risk_rules.RISK_PCT[config.risk_level], entry_risk_pct))
            quantity = min(quantity, risk_rules.position_size(budget, 1, detail["stop_distance"],
                                                              costs.fill_friction(symbol, price)))
        if quantity <= 0:
            return 0, "Portfolio risk or cash allows no shares at the opening price."
        return _multi_stock_entry(snapshot, quantity, gates)
    if cfg.get("strategy") == HIGH_RISK_INTRADAY_STRATEGY:
        facts = snapshot["facts"]
        book = facts["account"]["book"]
        link = venues.linked(connection, book)
        if link:
            remote = json.loads(link["snapshot"])
            live_basis = _remote_basis(remote)
            equity = risk_rules._num((live_basis or {}).get("equity"))
        else:
            live_basis = portfolio_equity(connection, book)
            equity = risk_rules._num((live_basis or {}).get("equity"))
        if not equity or equity <= 0 or not live_basis:
            return 0, "Current portfolio equity is unavailable."
        o, hr = _high_risk_sizing_settings(cfg, facts, level)
        room = equity * hr.max_open_stop_risk - _book_stop_risk(connection, book)
        if not math.isfinite(room) or room <= 0:
            return 0, "The portfolio has no remaining stop-risk budget."
        capped_risk_pct = min(o["risk_pct"], room / equity)
        capped_cfg = dict(_cap_live_position(cfg, level), _effective_risk_pct=capped_risk_pct)
        live_snapshot = dict(snapshot, facts=dict(facts, sizing_basis=live_basis))
        qty, entry = _stock_entry(live_snapshot, capped_cfg, level, gates=gates)
        if qty <= 0:
            return 0, entry
        stop_dist = risk_rules._num((entry.get("sizing") or {}).get("stop_distance")) or 0.0
        max_trade_budget = min(room, equity * o["risk_pct"])
        if stop_dist > 0 and qty * stop_dist > max_trade_budget + 1e-6:
            qty = min(qty, int(math.floor((max_trade_budget + 1e-9) / stop_dist)))
            if qty <= 0:
                return 0, "This order's stop risk exceeds the per-trade or portfolio stop-risk budget at current equity."
            entry = dict(entry, sizing=_resized(entry["sizing"], qty),
                         exit_state=_requantify(entry.get("exit_state"), qty))
        refusal = _position_size_refusal(
            connection, book, facts["close"], qty,
            extra_stop_risk=stop_dist * qty if stop_dist > 0 else float(facts["close"]) * qty,
            max_trade_risk_pct=o["risk_pct"],
        )
        if refusal:
            return 0, refusal
        return qty, entry
    return _stock_entry(snapshot, _cap_live_position(cfg, level), level, gates=gates)


def _multi_stock_entry(snapshot, quantity, gates):
    facts = snapshot["facts"]
    detail = facts["multi_sleeve_entry"]
    price = float(facts["close"])
    distance = min(price - .01, detail.get("stop_distance") or price)
    if distance <= 0:
        return 0, "No valid protective stop for this price."
    defensive = detail["sleeve"] == "defensive"
    if defensive:
        profile = exits.ExitProfile(MULTI_SLEEVE, stop_atr=1, flatten="none")
        atr, target = None, None
    else:
        profile = exits.ExitProfile.from_dict(detail["exit_profile"])
        atr = detail["thesis"]["atr"]
        target = price + atr * profile.target_atr if profile.target_atr else None
    stop = max(.01, price - distance)
    state = exits.ExitState("long", price, float(quantity), float(quantity), distance, stop, price, target=target)
    plan = risk_rules.build_exit_plan(price, stop_distance=distance, take_profit=target)
    sizing = dict(multi_sleeve_entry=detail, quantity=quantity, dollars_at_risk=(
        0 if defensive else quantity * distance), notional=price * quantity)
    data = dict(horizon=MULTI_SLEEVE, profile=profile.to_dict(), state=state.to_dict(), atr=atr,
                interval="1d", entry_candle=facts["candle_timestamp"], allow_overnight=True, pending=None)
    return quantity, dict(plan=plan, sizing=sizing, gates=gates, exit_state=data)


def _stock_entry(snapshot, cfg, level, order_size=None, gates=None):
    """(quantity, entry) for a long stock entry: ATR stop (pct fallback), R take-profit, ATR trail.

    Quantity is risk-based (see _stock_sizing). ``order_size`` is accepted for compatibility and ignored.
    ``gates`` is the passed Level 1 quote gate (_stock_quote_gate) recorded on the position.
    Returns (0, reason) when nothing can be bought within risk, cash or the position cap.
    """
    refusal = _overnight_refusal(cfg)
    if refusal:
        return 0, refusal
    detail = snapshot["facts"].get("multi_sleeve_entry")
    if cfg.get("horizon") == MULTI_SLEEVE and detail:
        return _multi_stock_entry(snapshot, detail["quantity"], gates)
    profile = _run_profile(cfg)
    if profile and cfg.get("strategy") != HIGH_RISK_INTRADAY_STRATEGY:
        profile = exits.risk_adjusted_profile(profile, level)
    sizing, distance, trail, atr = _stock_sizing(snapshot, cfg, level)
    qty = sizing["quantity"]
    if qty <= 0:
        return 0, sizing["reason"] or "Risk sizing allows no shares for this entry."
    policy = (snapshot["facts"].get("authorizing") or {}).get("policy")
    if sizing["stop_basis"] != "atr" and policy and policy_covers(policy, snapshot["facts"].get("interval")):
        # The backtest behind this strategy never entered without a usable ATR stop.
        return 0, "ATR is not ready yet, and this strategy was only tested with an ATR stop."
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
        "AND status IN ('pending','open','exiting','error','unresolved_exit')", (run_id, symbol)).fetchall() if venues.exists(
            connection, "automation_positions") else []
    if any(row["status"] in ("error", "unresolved_exit") for row in rows):
        return ("The exit engine owns this position: its exit failed and the exit engine retries it "
                "(manual action may be required).")
    if any(row["exit_state"] for row in rows):
        return "The exit engine manages this position's exits under its exit profile."
    if any(row["status"] == "exiting" for row in rows):
        return "An exit order for the managed position is still pending."
    return None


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
    # A ticket this app never sent, or Webull refused, is "rejected" or "failed". Any other ending can hide a fill, so the
    # exit engine settles it.
    if ticket and ticket["side"] == "SELL" and ticket["status"] not in ("rejected", "failed"):
        _update(connection, row["id"], "exiting", exit_ref=ticket["id"],
                note=f"{why}: sell ticket {ticket['id']} ({ticket['status']})."[:400])
        return ticket["id"]
    reason = "no durable SELL ticket" if not ticket else f"ticket {ticket['status']}"
    _update(connection, row["id"], "exiting", status="open", exit_at=None, exit_ref=None, exit_reason=None,
            note=f"SELL submission failed ({reason}); a later exit may retry."[:400])
    _clear_exit_dispatch(connection, row["id"])
    return None

def _exit_quantity(connection, run_id, symbol, shares):
    """Shares still assigned to this run, after reserving working sales on the instrument."""
    if not venues.exists(connection, "automation_positions"):
        return 0
    managed = connection.execute(
        "SELECT coalesce(sum(quantity), 0) FROM automation_positions WHERE run=? AND symbol=? "
        "AND instrument='stock' AND status IN ('open','exiting')", (run_id, symbol)).fetchone()[0]
    if not managed:
        return 0
    book = connection.execute("SELECT book FROM paper_automation_runs WHERE id=?", (run_id,)).fetchone()[0]
    if venues.linked(connection, book):
        reserved = connection.execute(
            "SELECT coalesce(sum(qty), 0) FROM tickets WHERE book=? AND code=? AND side='SELL' "
            "AND status NOT IN ('filled','cancelled','canceled','rejected','expired','failed')", (book, symbol)).fetchone()[0]
    else:
        reserved = connection.execute(
            "SELECT coalesce(sum(quantity), 0) FROM paper_orders WHERE account_id=? AND symbol=? "
            "AND side='sell' AND status='pending'", (book, symbol)).fetchone()[0]
    return max(0, min(int(managed), int(shares)) - int(reserved))


def _insert_position(connection, run, job, *, code, instrument, venue, quantity, entry_price, plan, sizing, gates,
                     order_id=None, ref=None, opened_at=None, exit_state=None):
    plan = plan if isinstance(plan, dict) else plan.to_dict()
    position_id = uuid4().hex
    connection.execute(
        """INSERT INTO automation_positions (id, run, book, symbol, code, instrument, venue, quantity, entry_price,
           exit_plan, high_water, sizing, gates, entry_job, entry_order, entry_ref, created_at, opened_at, status,
           exit_state)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (position_id, run["id"], run["book"], job["symbol"], code, instrument, venue, int(quantity), str(entry_price),
         json.dumps(plan), float(entry_price) if opened_at else None, json.dumps(sizing), json.dumps(gates),
         job["id"], order_id, ref, stamp(datetime.now(UTC)), opened_at, "open" if opened_at else "pending",
         json.dumps(exit_state) if exit_state else None))
    if opened_at:
        _record_thesis(connection, position_id, run["id"], job["symbol"], sizing, opened_at)
    _tag_entry_strategy(connection, job)


def _record_thesis(connection, position_id, run_id, symbol, sizing, opened_at):
    detail = sizing.get("multi_sleeve_entry")
    if not detail:
        return
    until = stamp(datetime.fromisoformat(opened_at) + timedelta(hours=detail["min_hold_hours"]))
    connection.execute(
        """INSERT INTO position_theses (position_id,run,symbol,sleeve,thesis_json,min_hold_until,
           entry_regime,event_status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(position_id) DO UPDATE SET min_hold_until=excluded.min_hold_until, updated_at=excluded.updated_at""",
        (position_id, run_id, symbol, detail["sleeve"], json.dumps(detail["thesis"]), until,
         detail["thesis"].get("regime"), detail["event_status"], opened_at, opened_at),
    )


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


def _selected_profile(selection, horizon, strategy=None, interval=None):
    """The ExitProfile validated with the fired strategy's scorecard (the primary's when none fired yet), or None when
    the selection carries none that is valid for ``horizon``."""
    members = (selection or {}).get("active") or []
    member = next((m for m in members if m["strategy"] == strategy), members[0] if members else None)
    if member and not policy_covers(member.get("policy"), interval):
        return None
    try:
        profile = exits.ExitProfile.from_dict(member["exit_profile"]) if member and member.get("exit_profile") else None
    except (TypeError, ValueError):
        return None
    return profile if profile and profile.horizon == horizon else None


def _symbol_cfg(cfg, *, selection=None, interval=None, strategy=None):
    """Materialize this ticker's exit profile (and, in Unified Auto-Horizon mode, its horizon) from its selection.

    The profile is the one the selected scorecard was validated with; without one it is the horizon default. On a
    pinned horizon an explicit owner profile wins. Scalp and intraday positions always flatten by the session end:
    "overnight allowed" applies to swing only."""
    if not cfg:
        return cfg
    if cfg.get("horizon_mode") != "auto":
        horizon = cfg.get("horizon")
        if cfg.get("selection") != AUTO or not horizon or not cfg.get("exit_profile"):
            return cfg
        default = exits.default_profile(horizon)
        profile = _selected_profile(selection, horizon, strategy, interval)
        if profile is None or exits.ExitProfile.from_dict(cfg["exit_profile"]) != default:
            return cfg
        if horizon != "swing" and profile.flatten == "none":
            profile = _dc_replace(profile, flatten="session_close")
        return dict(cfg, exit_profile=profile.to_dict())
    sym_horizon = (
        (selection or {}).get("horizon")
        or (exits.horizon_for_interval(interval) if interval else None)
        or "intraday"
    )
    if cfg.get("automation_mode") == "active" and sym_horizon not in ("swing", "multi_sleeve"):
        sym_horizon = "swing"
    allow_overnight = sym_horizon == "swing" and overnight_permitted(cfg)
    profile = _selected_profile(selection, sym_horizon, strategy, interval) or exits.default_profile(sym_horizon)
    if not allow_overnight and profile.flatten == "none":
        profile = _dc_replace(profile, flatten="session_close")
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


OVERNIGHT_REFUSAL = ("This exit profile holds positions overnight (swing horizon or no session flatten), and the "
                     "live engine stays flat at the close. Enable overnight holds on the run or set "
                     "INVEST_ALLOW_OVERNIGHT=1 (ensure INVEST_DISABLE_OVERNIGHT is not set).")


def _overnight_refusal(cfg):
    """OVERNIGHT_REFUSAL when the run's exit profile would hold overnight and overnight is not permitted, else None.
    Checked before any entry order is submitted (stock, Webull-routed and option entries); replay runs are exempt."""
    profile = _run_profile(cfg)
    return OVERNIGHT_REFUSAL if profile and holds_overnight(profile) and not overnight_permitted(cfg) else None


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
    flatten = "session_close" if holds_overnight(profile) and not overnight_permitted(cfg) else profile.flatten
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
    return dict(exit_state, state=signal_core.requantify(exit_state["state"], quantity).to_dict())


def _rebase_state(exit_state, fill):
    if not exit_state or fill is None:
        return exit_state
    return dict(exit_state, state=signal_core.rebase_state(exit_state["state"], fill).to_dict())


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
            if facts.get("multi_sleeve_entry"):
                sizing = dict(sizing, multi_sleeve_entry=facts["multi_sleeve_entry"], risk_basis="full_premium")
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


def awaited_order(c, book, order):
    """(whether a position still waits for this Webull order's result, units earlier reports proved executed)."""
    ref = order.get("ref")
    if order.get("side") == "BUY":
        row = c.execute("SELECT status, json_extract(sizing,'$.entry_filled_qty') FROM automation_positions WHERE entry_ref=? "
                        "AND venue='webull'", (ref,)).fetchone()
        return (row[0] == "pending", row[1] or 0) if row else (False, 0)
    row = c.execute("SELECT sizing FROM automation_positions WHERE venue='webull' AND status='exiting' AND exit_ref=?",
                    (ref,)).fetchone()
    if row:
        report = json.loads(row[0]).get("exit_fill") or {}
        report = report if report.get("ref") == ref else {}
        return not report.get("final"), report.get("quantity", 0)
    row = c.execute("""SELECT json_extract(s.value,'$.seen') FROM automation_positions p, json_each(p.sizing,'$.exit_uncertain') s
                       WHERE p.book=? AND p.status IN ('pending','open','exiting','error','unresolved_exit')
                       AND json_extract(s.value,'$.ref')=?""", (book, ref)).fetchone()
    return (True, row[0] or 0) if row else (False, 0)


def reconcile_entry_fill(connection, order):
    """Track cumulative broker quantity even before its execution average is available."""
    if order.get("side") != "BUY":
        return
    ref = order.get("ref")
    row = connection.execute("SELECT * FROM automation_positions WHERE entry_ref=? AND venue='webull'",
                             (ref,)).fetchone()
    if not row:
        return
    ticket = connection.execute("SELECT qty FROM tickets WHERE id=?", (ref,)).fetchone()
    if not ticket:
        return
    outcome = venues.order_outcome(order, ticket["qty"], json.loads(row["sizing"]).get("entry_filled_qty") or 0)
    if not outcome.filled or outcome.filled < 1:
        return
    filled = min(ticket["qty"], int(outcome.filled))
    sizing = json.loads(row["sizing"])
    status = row["status"]
    unopened = status in ("pending", "cancelled", "closed")
    held = 0 if unopened else row["quantity"]
    prior = sizing.get("entry_filled_qty", held)
    if filled < prior:
        return
    average = risk_rules._dec(outcome.price)
    previous_average = risk_rules._dec(sizing.get("entry_reported_average"))
    more = filled - prior
    if not more and (average is None or (average == previous_average and not sizing.get("entry_price_pending"))):
        return
    quantity = held + more
    # Units sold while the entry cost was unknown share the cost that is left with the units still held.
    unpriced = sum(sale["sold"] for sale in _sales_without_basis(sizing))
    if not quantity and (not unpriced or average is None):
        return
    basis = None
    if average is not None:
        disposed = risk_rules._dec(sizing.get("entry_disposed_basis"))
        if disposed is None and quantity + unpriced == filled:
            disposed = Decimal(0)
        if held == prior:
            basis = average
        elif disposed is not None:
            adjusted = (average * filled - disposed) / (quantity + unpriced)
            if adjusted > 0:
                basis = adjusted
        sizing["entry_reported_average"] = str(average)
        if basis is not None and unpriced:
            stop = _rebase(_plan_of(row), row["instrument"], basis).stop_loss
            for sale in _sales_without_basis(sizing):
                sale.update(entry=str(basis), stop=stop)
            sizing["entry_disposed_basis"] = str((disposed or 0) + basis * unpriced)
    sizing.update(entry_filled_qty=filled, entry_price_pending=basis is None)
    if not quantity:
        # Everything is sold already. settle_late_reports books those sales; nothing reopens.
        _update(connection, row["id"], status, sizing=json.dumps(sizing),
                entry_price=row["entry_price"] if basis is None else str(basis))
        return
    if unopened:
        for key in ("exit_dispatch_ref", "exit_fill", "exit_chase", "exit_alert", "exit_reads", "exit_uncertain"):
            sizing.pop(key, None)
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
    if unopened and changes.get("opened_at"):
        _record_thesis(connection, row["id"], row["run"], row["symbol"], sizing, changes["opened_at"])


# --- Tier 1 exit engine -----------------------------------------------------

TERMINAL_TICKET = ("cancelled", "canceled", "rejected", "expired", "failed")
OPTION_POLL_SECONDS = 5.0
EXIT_RETRY_SECONDS = 10.0
MAX_EXIT_ATTEMPTS = 10
ERROR_RETRY_SECONDS = 300.0       # an error position (exit failed MAX_EXIT_ATTEMPTS times) is retried this often

# Exits that do not depend on a price. They must go out: without a live quote they use the last known bid, discounted.
FORCED_EXITS = ("time_cutoff", "zero_dte_flatten", "session_flatten", "event_flatten", "adverse_news",
                "max_hold", "signal_reversal")
# Stock exits that act on time alone and may route while the last print is stale (price exits may not).
STOCK_TIME_EXITS = FORCED_EXITS + ("regime_exit", "momentum_rank_exit", "mean_reversion_target", "defensive_rebalance")
FORCED_RETRY_SECONDS = 30.0       # a mandatory exit in error is retried this often instead of ERROR_RETRY_SECONDS
TARGET_EXITS = ("take_profit", "scale_out")   # price goals: re-evaluated, never chased down
STOP_TTL_SECONDS, TARGET_TTL_SECONDS = 15, 30  # how long an unfilled Webull SELL rests before cancel and reprice
# Discounts by reprice number: options below a live bid, options below the last known bid, stocks below the last trade.
OPTION_STEPS = (Decimal(0), Decimal("0.05"), Decimal("0.10"))
STALE_OPTION_STEPS = (Decimal("0.10"), Decimal("0.20"), Decimal("0.30"))
STOCK_STEPS = (Decimal("0.005"), Decimal("0.01"), Decimal("0.02"))
CHASE_ALERT_COUNT = 3
STALE_ALERT_SECONDS = 120.0
_option_polled = {}
_quote_seen = {}   # (database, position) -> when a live quote or trade last backed its price exits


def exit_ttl(reason):
    return TARGET_TTL_SECONDS if reason in TARGET_EXITS else STOP_TTL_SECONDS


def _chase(row):
    """The unfinished protective exit of this position as {reason, count of orders cancelled for a new price}, or None.
    It keeps its original reason, so a price bounce never leaves the remainder waiting."""
    return json.loads(row.get("sizing") or "{}").get("exit_chase")


def _latch(c, row, reason):
    """Record a protective exit the moment it triggers. A refused order, a missing price or a restart then retries it,
    even when the price has recovered since. Price goals are not latched: they are re-evaluated."""
    if reason and reason not in TARGET_EXITS:
        c.execute("""UPDATE automation_positions SET sizing=json_set(sizing,'$.exit_chase',json(?))
                     WHERE id=? AND json_extract(sizing,'$.exit_chase') IS NULL""",
                  (json.dumps({"reason": reason, "count": 0}), row["id"]))


def _start_chase(c, row, now):
    """Record that a protective SELL ended unfilled or part-filled; the remainder is re-routed at the next price."""
    if not row["exit_reason"] or row["exit_reason"] in TARGET_EXITS:
        return
    sizing = json.loads(c.execute("SELECT sizing FROM automation_positions WHERE id=?", (row["id"],)).fetchone()[0])
    count = int((sizing.get("exit_chase") or {}).get("count") or 0) + 1
    sizing["exit_chase"] = {"reason": row["exit_reason"], "count": count}
    c.execute("UPDATE automation_positions SET sizing=?, exit_at=NULL WHERE id=?", (json.dumps(sizing), row["id"]))
    if count >= CHASE_ALERT_COUNT:
        _alert(c, row["id"], "exit_unfilled", f"Protective sell still unfilled after {count} orders; repricing.", now)


def _alert(c, position_id, code, message, now):
    """Keep one visible alert per position (sizing.exit_alert) and log it once."""
    row = c.execute("SELECT code, json_extract(sizing,'$.exit_alert.code') AS last FROM automation_positions WHERE id=?",
                    (position_id,)).fetchone()
    if not row or row["last"] == code:
        return
    c.execute("UPDATE automation_positions SET sizing=json_set(sizing,'$.exit_alert',json(?)) WHERE id=?",
              (json.dumps({"code": code, "message": message[:300], "at": stamp(now)}), position_id))
    import logging
    logging.getLogger(__name__).error("Exit alert for %s: %s", row["code"], message)


def _watch_quote(db_path, row, now, live):
    """Alert when an open position has had no live price for STALE_ALERT_SECONDS of the regular session: its price
    exits are blind until quotes return (time exits still run)."""
    key = (str(db_path), row["id"])
    bounds = trading_bounds(now.astimezone(UTC), "RTH")
    if live or not bounds or not bounds[0] <= now < bounds[1] or key not in _quote_seen:
        _quote_seen[key] = now
        if live and (json.loads(row["sizing"]).get("exit_alert") or {}).get("code") == "stale_quote":
            with transaction(db_path) as c:
                c.execute("UPDATE automation_positions SET sizing=json_remove(sizing,'$.exit_alert') WHERE id=?",
                          (row["id"],))
    elif (now - _quote_seen[key]).total_seconds() >= STALE_ALERT_SECONDS:
        with transaction(db_path) as c:
            _alert(c, row["id"], "stale_quote", "No live price for over 2 minutes; price stops cannot act.", now)


def _venue_open(row, now):
    """Webull takes CORE-session DAY orders only, and a local market order fills in regular hours only (order_hours), so
    their SELLs wait for the regular session. A local option needs a fresh quote instead."""
    if row["venue"] != "webull" and row["instrument"] != "stock":
        return True
    bounds = trading_bounds(now.astimezone(UTC), "RTH")
    return bool(bounds and bounds[0] <= now < bounds[1])


def _exit_waited(row, now):
    """Seconds an exit order has gone without a result. A local market order rests while the market is closed."""
    since = datetime.fromisoformat(row["exit_at"])
    if row["exit_order"] is not None:
        bounds = trading_bounds(now.astimezone(UTC), "RTH")
        if not bounds or not bounds[0] <= now < bounds[1]:
            return 0.0
        since = max(since, bounds[0])
    return (now - since).total_seconds()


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


def _quotes_now(db_path, codes):
    """Read option quotes over the network. Never call this from the exit loop."""
    try:
        return option_chain.quotes(db_path, codes)
    except Exception:
        return {}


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


def _opening_entry_expired(c, order_id, now):
    """Cancel working local entries when a session, run, or opening decision stops accepting fills."""
    from . import standing

    row = c.execute("""SELECT j.*, o.order_type, p.id AS position, r.enabled, r.paused_at FROM paper_orders o
                       JOIN paper_automation_jobs j ON j.order_id=o.id JOIN paper_automation_runs r ON r.id=j.run_id
                       JOIN automation_positions p ON p.entry_order=o.id
                       WHERE o.id=? AND o.status='pending' AND o.side='buy' AND r.replay_start IS NULL""",
                    (order_id,)).fetchone()
    if not row:
        return False
    if not row["enabled"] or row["paused_at"]:
        reason = "The automation is paused or stopped."
    elif row["order_type"] == "limit" and row["interval"] == "1d" and (
            now - datetime.fromisoformat(row["cutoff"]) > MAX_DECISION_AGE):
        reason = "The opening price stayed above the checked limit until the decision expired."
    else:
        cfg = _entry_cfg(_settings(c, row["run_id"]), (_snapshot(c, row["snapshot_id"]) or {}).get("facts"),
                         connection=c, run_id=row["run_id"], symbol=row["symbol"], interval=row["interval"])
        reason = _entry_time_refusal(cfg, now)
        if not reason and standing.broker_cancel_due(c, row["book"], now, cfg=cfg):
            reason = "The session or its loss controls stopped new entries."
    if not reason:
        return False
    _reject_fill(c, order_id, row, reason)
    _update(c, row["position"], "pending", status="cancelled", closed_at=stamp(now), note=reason)
    return True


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
            elif order and _opening_entry_expired(c, row["entry_order"], now):
                return "cancelled"
            elif not order or order["status"] == "rejected":
                _update(c, row["id"], "pending", status="cancelled", closed_at=stamp(now),
                        note=(order["reason"] if order else None) or "Entry order was not filled.")
                return "cancelled"
        elif row["entry_ref"]:
            ticket = c.execute("SELECT status, price, qty FROM tickets WHERE id=?", (row["entry_ref"],)).fetchone()
            terminal = ticket and ticket["status"] in ("filled", *TERMINAL_TICKET)
            if row["venue"] == "webull":
                link = venues.linked(c, row["book"])
                orders = json.loads(link["snapshot"]).get("broker_orders", []) if link else []
                broker_order = next((order for order in orders if order["ref"] == row["entry_ref"]
                                     and order["side"] == "BUY"), {})
                reconcile_entry_fill(c, broker_order)
                if c.execute("SELECT status FROM automation_positions WHERE id=?", (row["id"],)).fetchone()[0] == "open":
                    return "open"
                if terminal and (ticket["status"] == "filled"
                                 or venues.awaited_outcome(c, row["book"], broker_order, ticket["qty"])[1].kind == "uncertain"):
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
        _record_thesis(c, row["id"], row["run"], row["symbol"], json.loads(row["sizing"]), fill[1])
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
    """Keep the largest cumulative SELL report, at its newest average price, until the exit engine settles its ticket.
    ``final`` marks a finished order whose filled quantity (zero included) is certain."""
    if order.get("side") != "SELL" or not order.get("ref"):
        return
    row = connection.execute(
        """SELECT p.id, p.sizing, t.qty FROM automation_positions p JOIN tickets t ON t.id=p.exit_ref AND t.book=p.book
           WHERE p.venue='webull' AND p.status='exiting' AND p.exit_ref=?""", (order["ref"],)).fetchone()
    if not row:
        return
    sizing = json.loads(row["sizing"])
    prior = sizing.get("exit_fill") or {}
    if prior.get("ref") != order["ref"]:
        prior = {}
    outcome = venues.order_outcome(order, row["qty"], prior.get("quantity", 0))
    filled, price, final = outcome.filled, outcome.price, outcome.settled
    if outcome.kind == "uncertain" and not prior.get("final"):
        _alert(connection, row["id"], "exit_unresolved", "Webull ended this sell order without saying how much of it "
               "filled. What it may have sold is not sold again until it does; check the paper account.", datetime.now(UTC))
        sizing = json.loads(connection.execute("SELECT sizing FROM automation_positions WHERE id=?", (row["id"],)).fetchone()[0])
    known, read_at = prior.get("quantity", -1), order.get("read_at") or ""
    if filled is None or filled < known or not (filled or final):
        return
    if filled == known and prior.get("price") and (price is None or read_at < prior.get("read_at", "")):
        price, read_at = prior["price"], prior.get("read_at", "")     # an older read never replaces a newer average
    report = dict(ref=order["ref"], quantity=int(filled), price=price, final=final or prior.get("final", False),
                  read_at=read_at)
    if report != prior:
        sizing["exit_fill"] = report
        _update(connection, row["id"], "exiting", sizing=json.dumps(sizing))


def _sale(row, sold, now=None):
    """What a sale needs to be priced later: its units, time (when it was sent, if it never settled), reason, and the
    basis and stop the position had then."""
    sizing = json.loads(row["sizing"])
    report = sizing.get("exit_fill") or {}
    return dict(ref=row["exit_ref"], sold=sold, at=stamp(now) if now else row["exit_at"], reason=row["exit_reason"],
                entry=None if sizing.get("entry_price_pending") else row["entry_price"],
                stop=json.loads(row["exit_plan"]).get("stop_loss"),
                **({"seen": report["quantity"]} if report.get("ref") == row["exit_ref"] and report["quantity"] else {}))


def _sales_without_basis(sizing):
    """Unresolved sales settled before Webull reported what the units had cost."""
    return [sale for key in ("exit_unpriced", "exit_uncertain") for sale in sizing.get(key, ())
            if sale.get("entry", "") is None]


def _dispose(sizing, row, sold):
    """Take ``sold`` units at the position's basis out of the entry cost, for a later correction of the entry price.
    While that basis is unknown only their sale record keeps them (see reconcile_entry_fill)."""
    total = sizing.get("entry_filled_qty", row["quantity"])
    disposed = risk_rules._dec(sizing.get("entry_disposed_basis")) if total != row["quantity"] else Decimal(0)
    if disposed is not None and not sizing.get("entry_price_pending"):
        disposed += Decimal(row["entry_price"]) * min(sold, row["quantity"])
    sizing.update(entry_filled_qty=total, entry_disposed_basis=None if disposed is None else str(disposed))


def _undispose(sizing, sale, units):
    """Reverse _dispose for units that turned out not to be sold."""
    disposed = risk_rules._dec(sizing.get("entry_disposed_basis"))
    if disposed is not None and sale["entry"] is not None:
        sizing["entry_disposed_basis"] = str(disposed - Decimal(sale["entry"]) * units)


def _state_with(exit_state, quantity, **changes):
    """The stored exit state managing ``quantity`` units, or None when the position has none."""
    if not exit_state:
        return None
    data = json.loads(exit_state)
    state = _dc_replace(exits.ExitState.from_dict(data["state"]), remaining_quantity=float(quantity), **changes)
    return json.dumps(dict(data, state=state.to_dict()))


def shelve_unanswered_sell(c, position_id, now):
    """Webull never reported the result of this position's SELL, and its session is over. Only the managed quantity less
    that whole order is proven to be left, so that remainder is managed on and the other units wait for the report. With
    no proven remainder the position keeps waiting behind the order."""
    row = dict(c.execute("SELECT * FROM automation_positions WHERE id=?", (position_id,)).fetchone())
    ticket = c.execute("SELECT qty FROM tickets WHERE id=?", (row["exit_ref"],)).fetchone()
    if row["status"] != "exiting" or not ticket:
        return
    proven = row["quantity"] - ticket["qty"]
    if proven > 0:
        sizing = json.loads(row["sizing"])
        _dispose(sizing, row, ticket["qty"])
        sizing["exit_uncertain"] = [*sizing.get("exit_uncertain", ()), _sale(row, ticket["qty"])]
        state = row["exit_state"]
        if state:
            data = json.loads(state)
            levels = int((data.get("pending") or {}).get("levels") or 0)
            state = _state_with(json.dumps(dict(data, pending=None, scale_out_partial=0)), proven,
                                scaled_levels_done=exits.ExitState.from_dict(data["state"]).scaled_levels_done + levels)
        _update(c, position_id, "exiting", status="open", quantity=proven, sizing=json.dumps(sizing), exit_state=state,
                exit_order=None, exit_ref=None, exit_at=None, exit_attempts=0,
                note=f"The result of a sell order for {ticket['qty']} is unknown; {proven} remain managed.")
        _clear_exit_dispatch(c, position_id)
    _alert(c, position_id, "exit_unresolved", f"Webull never reported the result of an earlier sell order for "
           f"{ticket['qty']}, so they may be sold already. They are not sold again until Webull reports that order; check "
           "it in the paper account.", now)


def _await_uncertain(c, position_id):
    """The proven units of a position are gone. When others still wait for the report of an unanswered SELL, the position
    goes back behind that order instead of closing. True when it did."""
    row = c.execute("SELECT * FROM automation_positions WHERE id=?", (position_id,)).fetchone()
    sizing = json.loads(row["sizing"])
    waiting = sizing.pop("exit_uncertain", None)
    if not waiting:
        return False
    sale = waiting.pop(0)
    if waiting:
        sizing["exit_uncertain"] = waiting
    _undispose(sizing, sale, sale["sold"])
    sizing.pop("exit_fill", None)
    if sale.get("seen"):        # what Webull already reported sold still counts against a later refusal
        sizing["exit_fill"] = dict(ref=sale["ref"], quantity=sale["seen"], final=False)
    _update(c, position_id, "closed", status="exiting", quantity=sale["sold"], sizing=json.dumps(sizing),
            exit_ref=sale["ref"], exit_order=None, exit_reason=sale["reason"], exit_at=sale["at"], exit_price=None,
            closed_at=None, exit_state=_state_with(row["exit_state"], sale["sold"]))
    return True


def write_off_unanswered(c, position_id):
    """The account holds nothing, so no unanswered SELL of this position can leave units behind. Free their tickets and
    keep the sales, so a late report can still book them."""
    row = dict(c.execute("SELECT * FROM automation_positions WHERE id=?", (position_id,)).fetchone())
    sizing = json.loads(row["sizing"])
    sales = sizing.pop("exit_uncertain", [])
    if row["exit_ref"]:
        sales = [*sales, _sale(row, row["quantity"])]
    if not sales:
        return
    # What each of them sold is only assumed, so a price alone does not book it.
    sizing["exit_unpriced"] = [*sizing.get("exit_unpriced", ()), *(dict(sale, assumed=True) for sale in sales)]
    c.execute("UPDATE automation_positions SET sizing=? WHERE id=?", (json.dumps(sizing), position_id))
    c.executemany("UPDATE tickets SET status='expired' WHERE id=? AND status IN ('unconfirmed','uncertain')",
                  [(sale["ref"],) for sale in sales])


LATE_REPORTS = timedelta(days=7)     # how far back Webull's order history reaches by default


def settle_late_reports(c, book, orders):
    """Apply Webull reports about SELLs their position no longer waits for: units of an unanswered order that were never
    sold come back, and a sale whose price was missing is booked at the basis it had when it settled."""
    reports = {order["ref"]: order for order in orders if order["side"] == "SELL"}

    def judge(sale):
        """The sale with every unit reported sold so far, and its order's outcome."""
        ticket = c.execute("SELECT qty FROM tickets WHERE id=?", (sale["ref"],)).fetchone()
        outcome = venues.order_outcome(reports.get(sale["ref"], {}), ticket["qty"] if ticket else sale["sold"],
                                       sale.get("seen", 0))
        if not outcome.settled and (outcome.filled or 0) > sale.get("seen", 0):
            sale = dict(sale, seen=int(outcome.filled))
        return sale, outcome

    marked = "coalesce(json_extract(sizing,'$.exit_unpriced'), json_extract(sizing,'$.exit_uncertain')) IS NOT NULL"
    rows = c.execute(f"""SELECT * FROM automation_positions WHERE book=? AND status IN ('open','exiting','error','unresolved_exit') AND {marked}
                         UNION ALL SELECT * FROM automation_positions WHERE book=? AND closed_at>=? AND status='closed'
                         AND {marked}""", (book, book, stamp(datetime.now(UTC) - LATE_REPORTS))).fetchall()
    for row in map(dict, rows):
        sizing, uncertain, unpriced, booked, back = json.loads(row["sizing"]), [], [], [], 0
        for sale, outcome in map(judge, sizing.pop("exit_uncertain", ())):
            if not outcome.settled:
                uncertain.append(sale)
                continue
            sold = min(sale["sold"], int(outcome.filled))
            _undispose(sizing, sale, sale["sold"] - sold)
            back += sale["sold"] - sold
            sizing["exit_unpriced"] = [*sizing.get("exit_unpriced", ()), dict(sale, sold=sold)]
        for sale, outcome in map(judge, sizing.pop("exit_unpriced", ())):
            if outcome.settled and not outcome.filled:
                continue                    # nothing was sold, so there is nothing to book
            if outcome.settled:
                sale = {key: value for key, value in sale.items() if key != "assumed"}
                sale["sold"] = min(sale["sold"], int(outcome.filled))
            price = outcome.price or sale.get("price")
            if price is not None:
                sale = dict(sale, price=str(price))     # kept for a sale that still waits for its entry cost
            if price is None or sale.get("assumed") or sale.get("entry", row["entry_price"]) is None:
                unpriced.append(sale)
            else:
                booked.append((sale, price))
        sizing.update({key: sales for key, sales in (("exit_uncertain", uncertain), ("exit_unpriced", unpriced)) if sales})
        if json.loads(row["sizing"]) == sizing:
            continue
        if not uncertain and (sizing.get("exit_alert") or {}).get("code") == "exit_unresolved" and row["status"] != "exiting":
            sizing.pop("exit_alert")
        quantity = row["quantity"] + back
        c.execute("UPDATE automation_positions SET sizing=?, quantity=?, exit_state=? WHERE id=?",
                  (json.dumps(sizing), quantity,
                   _state_with(row["exit_state"], quantity) if back else row["exit_state"], row["id"]))
        from . import standing
        for sale, price in booked:
            if row["status"] == "closed" and row["exit_ref"] == sale["ref"]:
                c.execute("UPDATE automation_positions SET exit_price=? WHERE id=? AND exit_price IS NULL", (str(price), row["id"]))
            standing.record_exit(c, dict(row, exit_order=None, exit_ref=sale["ref"], exit_reason=sale["reason"],
                                         quantity=sale["sold"], entry_price=sale.get("entry", row["entry_price"]),
                                         exit_plan=json.dumps({"stop_loss": sale["stop"]}) if "stop" in sale else row["exit_plan"]),
                                 price, sale["sold"], datetime.fromisoformat(sale["at"]), review=False)
        standing.review_stops(c, row["run"], row["entry_strategy"], datetime.now(UTC), release=True)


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
        status, price, reason, sold, chased = None, None, None, 0, False
        if row["exit_order"] is not None:
            order = c.execute("""SELECT o.status, o.reason, o.quantity, f.price FROM paper_orders o
                                 LEFT JOIN paper_fills f ON f.order_id=o.id WHERE o.id=?""",
                              (row["exit_order"],)).fetchone()
            status, price, reason = (order["status"], order["price"], order["reason"]) if order else ("rejected", None, None)
            sold = order["quantity"] or 0 if order else 0
        elif row["exit_ref"]:
            ticket = c.execute("SELECT status, price, qty FROM tickets WHERE id=?", (row["exit_ref"],)).fetchone()
            status = ticket["status"] if ticket else "rejected"
            remote = row["venue"] == "webull"      # its ticket price is only the requested limit
            price = ticket["price"] if ticket and not remote else None
            sold = ticket["qty"] if ticket and status == "filled" else 0
            if ticket and remote and status in ("filled", *TERMINAL_TICKET):
                link = venues.linked(c, row["book"])
                snapshot = json.loads(link["snapshot"]) if link else {}
                uncertain = False
                for order in snapshot.get("broker_orders", ()):
                    if order["ref"] == row["exit_ref"]:
                        reconcile_exit_fill(c, order)
                        uncertain = venues.awaited_outcome(c, row["book"], order, ticket["qty"])[1].kind == "uncertain"
                sizing = json.loads(c.execute(
                    "SELECT sizing FROM automation_positions WHERE id=?", (row["id"],)).fetchone()[0])
                report = sizing.get("exit_fill") or {}
                report = report if report.get("ref") == row["exit_ref"] else {}
                # "rejected" and "failed" without a report are refusals of the place request itself.
                if status != "filled" and not report.get("final") and (
                        status not in ("rejected", "failed") or uncertain or report.get("quantity")):
                    # Selling the original quantity again could sell shares this position no longer owns.
                    _alert(c, row["id"], "exit_unresolved", "Webull ended this sell order without saying how much of it "
                           "filled. No new sell is sent until it does; check the paper account.", now)
                    return None
                if status != "filled" or report.get("final"):
                    sold = min(ticket["qty"], report.get("quantity", 0))
                price = report.get("price")
                if sold >= row["quantity"] and not price and row["exit_at"] and \
                        (now - datetime.fromisoformat(row["exit_at"])).total_seconds() < STALE_ALERT_SECONDS:
                    return None     # nothing is left to protect, so give the execution price time to arrive
            if status in TERMINAL_TICKET:
                # An order cancelled for a new price is not a failed attempt.
                chased = remote and bool(sold or status in ("cancelled", "canceled", "expired"))
                status = "filled" if sold else "rejected"
        else:
            return None
        if status == "filled":
            def book():
                """Record the realized result once the sale is settled on the position, or note that its price is missing."""
                pending = json.loads(row["sizing"]).get("entry_price_pending")
                if sold and row["venue"] == "webull" and (price is None or pending):
                    c.execute("""UPDATE automation_positions SET sizing=json_set(sizing,'$.exit_unpriced',
                                 json_insert(coalesce(json_extract(sizing,'$.exit_unpriced'),'[]'),'$[#]',json(?)))
                                 WHERE id=?""", (json.dumps(dict(_sale(row, sold, now), price=price)), row["id"]))
                    from . import standing
                    standing.review_stops(c, row["run"], row["entry_strategy"], now)
                elif sold and price is not None and not pending:
                    from . import standing
                    standing.record_exit(connection=c, row=row, price=price, sold=sold, now=now)

            if sold and row["venue"] == "webull":
                # Read the updated sizing after reconcile_exit_fill added the broker's sale report.
                sizing = json.loads(c.execute("SELECT sizing FROM automation_positions WHERE id=?",
                                             (row["id"],)).fetchone()[0])
                _dispose(sizing, row, sold)
                _update(c, row["id"], "exiting", sizing=json.dumps(sizing))
            held = _held(c, row)
            data = json.loads(row["exit_state"]) if row.get("exit_state") else None
            if data and data.get("pending"):
                result = _settle_reduce(c, row, data, held, price, now, sold)
                waits = result == "closed" and _await_uncertain(c, row["id"])
                book()
                return "partial" if waits else result
            remaining = max(0, row["quantity"] - sold)
            if held is not None:
                remaining = min(held, remaining)
            sizing_cur = json.loads(c.execute("SELECT sizing FROM automation_positions WHERE id=?", (row["id"],)).fetchone()[0])
            opt_trim = sizing_cur.pop("option_pending_trim", None) if isinstance(sizing_cur, dict) else None
            if opt_trim is not None:
                extra = {"sizing": json.dumps(sizing_cur)}
                if sold >= int(opt_trim.get("quantity") or 1):
                    plan_dict = json.loads(row["exit_plan"])
                    plan_dict["scaled_levels_done"] = max(int(plan_dict.get("scaled_levels_done") or 0), int(opt_trim.get("levels_done") or 1))
                    extra["exit_plan"] = json.dumps(plan_dict)
                if remaining:
                    _update(c, row["id"], "exiting", status="open", quantity=remaining, exit_order=None, exit_ref=None,
                            exit_at=None, exit_attempts=0,
                            note=f"Trimmed {sold} option contract(s) at {price or 'unreported price'}; {remaining} remain.", **extra)
                    _clear_exit_dispatch(c, row["id"])
                    book()
                    return "partial"
                _update(c, row["id"], "exiting", status="closed", quantity=0, exit_price=None if price is None else str(price),
                        closed_at=stamp(now), **extra)
                _clear_exit_dispatch(c, row["id"])
                book()
                return "closed"
            if remaining:
                extra = {}
                if data:
                    state = _dc_replace(exits.ExitState.from_dict(data["state"]), remaining_quantity=float(remaining))
                    extra["exit_state"] = json.dumps(dict(data, state=state.to_dict(), pending=None))
                _update(c, row["id"], "exiting", status="open", quantity=remaining, exit_order=None, exit_ref=None,
                        exit_attempts=0, note=f"Exited part at {price or 'a price not reported yet'}; {remaining} remain.", **extra)
                _clear_exit_dispatch(c, row["id"])
                if chased:
                    _start_chase(c, row, now)
                book()
                return "partial"
            _update(c, row["id"], "exiting", status="closed", exit_price=None if price is None else str(price),
                    closed_at=stamp(now))
            _clear_exit_dispatch(c, row["id"])
            waits = _await_uncertain(c, row["id"])
            book()
            return "partial" if waits else "closed"
        if status == "rejected":
            _exit_failed(c, row["id"], 0 if chased else row["exit_attempts"],
                         "The unfilled order was cancelled for a new price." if chased
                         else reason or "Exit order was rejected.")
            if chased:
                c.execute("UPDATE automation_positions SET exit_attempts=max(0, exit_attempts-1) WHERE id=?", (row["id"],))
                _start_chase(c, row, now)
            return "reprice" if chased else "failed"
    return None


def _exit_failed(c, position_id, attempts, reason):
    final = attempts >= MAX_EXIT_ATTEMPTS
    retry = f"Exit failed; manual action required (the exit engine retries every {int(ERROR_RETRY_SECONDS // 60)} " \
        "minutes): "
    _update(c, position_id, "exiting", status="error" if final else "open", exit_order=None, exit_ref=None,
            note=(retry if final else "Exit retry pending: ") + str(reason)[:300])
    _clear_exit_dispatch(c, position_id)
    if final:
        _alert(c, position_id, "exit_failed", f"Exit failed {attempts} times: {reason}", datetime.now(UTC))
    # A failed scale-out leaves its level unbooked; a later bar touching the level may retry it.
    c.execute("UPDATE automation_positions SET exit_state=json_set(exit_state, '$.pending', json('null')) "
              "WHERE id=? AND exit_state IS NOT NULL", (position_id,))
    c.execute("UPDATE automation_positions SET sizing=json_remove(sizing, '$.option_pending_trim') "
              "WHERE id=? AND json_extract(sizing, '$.option_pending_trim') IS NOT NULL", (position_id,))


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
            exit_attempts=0, exit_state=json.dumps(data), note=f"Scaled out {sold} at {price or 'a price not reported yet'}; {remaining} remain.")
    _clear_exit_dispatch(c, row["id"])
    return "partial"


def _plan_of(row):
    return risk_rules.ExitPlan.from_dict(json.loads(row["exit_plan"]))


def _new_bars(db_path, row, now, opened, last_bar):
    """bar_reads.new_bars for one position row, on a connection of its own."""
    with _reader(db_path) as reader:
        return new_bars(reader, row["code"], now, opened, last_bar)


def _same_day_deadline(reader, row, cfg, cutoff):
    """``cutoff`` limited to the close of the entry day for an option that a scalp or intraday entry opened.

    Only swing positions stay open overnight. An option opened before that rule carries just its expiry cutoff, so the
    horizon comes from the entry's frozen policy, or for older entries from the run's horizon or the entry interval."""
    job = reader.execute(
        """SELECT j.interval, json_type(s.snapshot_json, '$.facts.entry_policy') AS frozen,
                  json_extract(s.snapshot_json, '$.facts.entry_policy.horizon') AS horizon
           FROM paper_automation_jobs j LEFT JOIN decision_snapshots s ON s.id=j.snapshot_id WHERE j.id=?""",
        (row["entry_job"],)).fetchone() if row["entry_job"] else None
    if job and job["frozen"]:
        horizon = job["horizon"]
    else:
        horizon = (cfg or {}).get("horizon")
        if not horizon and (cfg or {}).get("horizon_mode") == "auto":
            interval = job["interval"] if job else _run(reader, row["run"])["interval"]
            horizon = exits.horizon_for_interval(interval)
    bounds = trading_bounds(datetime.fromisoformat(row["created_at"]), "RTH")
    if horizon not in ("scalp", "intraday") or not bounds:
        return cutoff
    close = bounds[1] - SESSION_FLATTEN_LEAD
    return min(cutoff, close) if cutoff else close


def _option_timing(reader, row, plan):
    """Read the frozen hold budget, with a time-only safety envelope for pre-fix scalp positions."""
    if plan.premium_atr is not None:
        return plan.time_cutoff, plan.max_hold_seconds
    from .standing import position_settings
    cfg = position_settings(reader, row) or _settings(reader, row["run"])
    profile = _run_profile(cfg)
    if not profile or profile.horizon != "scalp":
        return _same_day_deadline(reader, row, cfg, plan.time_cutoff), None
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
            orig_qty = int(json.loads(row["sizing"]).get("quantity") or row["quantity"]) if row.get("sizing") else int(row["quantity"])
            decision = option_strategy.exit_check(
                plan, bar, now=now, high_water=water, quantity=int(row["quantity"]), original_quantity=orig_qty,
            )
            return risk_rules.OptionTrimDecision(**decision), decision["high_water"], last_bar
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


def _mandatory_exit(db_path, row, now):
    """The mandatory exit (FORCED_EXITS) due now, or None. It needs no price, so it is also checked while a price stop
    is latched. Max hold in bars is left out for stocks: without prints no bar completes."""
    forced = _multi_forced_reason(db_path, row, now)
    if forced:
        return forced
    if row["instrument"] == "option":
        decision = _evaluate(db_path, row, now, {})[0]
        return decision.reason if decision is not None and decision.reason in FORCED_EXITS else None
    if row.get("exit_state"):
        data = json.loads(row["exit_state"])
        with _reader(db_path) as reader:
            context = _profile_context(reader, row, data, now)
        carried = risk_rules.to_eastern(datetime.fromisoformat(row["opened_at"])).date() < risk_rules.to_eastern(now).date()
        context.update(now=now, session_close=now if carried else _session_flatten_time(now))
        profile = _dc_replace(_live_profile(data), max_hold_bars=None)
        reason = exits._close_reason(profile, exits.ExitState.from_dict(data["state"]), exits.ExitContext.of(context))
        return reason if reason in FORCED_EXITS else None
    plan = _plan_of(row)
    if plan.time_cutoff is None or now < plan.time_cutoff:
        return None
    return "zero_dte_flatten" if plan.zero_dte else "time_cutoff"


def _supersede(db_path, row, chase, now):
    """A due mandatory exit takes over a latched or chased price stop of an open position, so a missing live quote can
    no longer hold it back. Returns the chase to act on. An order already at the venue keeps its own fence."""
    if chase["reason"] in FORCED_EXITS:
        return chase
    due = _mandatory_exit(db_path, row, now)
    if not due:
        return chase
    chase = dict(chase, reason=due)
    with transaction(db_path) as c:
        c.execute("""UPDATE automation_positions SET sizing=json_set(sizing,'$.exit_chase',json(?))
                     WHERE id=? AND status='open'""", (json.dumps(chase), row["id"]))
    return chase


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
    return signal_core.session_flatten_time(moment, SESSION_FLATTEN_LEAD)


@lru_cache(maxsize=512)
def _held_event_status(db_path, symbol, minute):
    return multi_sleeve.read_event_status(symbol, minute, db_path=db_path)


def _multi_forced_reason(db_path, row, now):
    detail = json.loads(row["sizing"]).get("multi_sleeve_entry") if "sizing" in row.keys() else None
    if not detail or detail["sleeve"] == "defensive":
        return None
    if row["instrument"] == "option":
        plan = _plan_of(row)
        if plan.time_cutoff and now >= plan.time_cutoff:
            return "time_cutoff"
    with _reader(db_path) as reader:
        if _multi_adverse(db_path, reader, row["run"], row["symbol"], now, row["opened_at"]):
            return "adverse_news"
    moment = now.replace(second=0, microsecond=0)
    if _held_event_status(db_path, row["symbol"], moment).get("trading_days_away") == 0:
        return "event_flatten"
    return None


def _profile_context(reader, row, data, now):
    """ExitContext inputs read from Tier 2 / signal state: signal flip after entry, regime, event state."""
    record = None
    if venues.exists(reader, "automation_signals"):
        found = reader.execute("SELECT signal_json FROM automation_signals WHERE run=? AND symbol=?",
                               (row["run"], row["symbol"])).fetchone()
        record = json.loads(found[0]) if found else None
    record = record or {}
    entry = row["entry_strategy"] if "entry_strategy" in row.keys() else None
    params = json.loads(row["entry_params"]) if entry and row["entry_params"] else None
    flipped, regime_ok = signal_core.entry_signal(record, entry, params, interval=data.get("interval"),
                                                  entry_candle=data.get("entry_candle") or "0")     # none: any candle
    # Tier 2 wrote the verdict to memory (news_watch.py). It acts for a limited time and only on a position opened
    # before its headlines came out; a run with news off or a replay never uses it.
    side = (data.get("state") or {}).get("side") or "long"
    news_material = bool(record.get("news_material")) or (
        news_watch.material(row["symbol"], now, side, row["opened_at"]) and news_watch.covers(reader, row["run"]))
    event = exits.event_state(now, row["symbol"], _event_calendar(), news_material)
    if data.get("horizon") == MULTI_SLEEVE:
        hold = reader.execute("SELECT min_hold_until FROM position_theses WHERE position_id=?", (row["id"],)).fetchone()
        if hold and not exits.signal_exit_allowed(now, hold[0]):
            flipped, regime_ok = False, None
        # The Multi-Sleeve monitor handles its material verdicts as immediate protective exits.
        event = exits.event_state(now, row["symbol"], _event_calendar())
    return {"atr": data.get("atr"), "signal_flipped": flipped, "regime_ok": regime_ok, "event": event,
            "signal_at": signal_core.exit_signal_time(record, data.get("interval") or record.get("interval")),
            "cost_allowance_per_unit": data.get("cost_allowance") or 0.0}


def _live_profile(data):
    """The stored profile as exit_step applies it, kept overnight only when permitted for this position."""
    return signal_core.minute_profile(_execution_profile(data), data.get("interval") or "1m",
                                      overnight=overnight_permitted(data))


def _execution_profile(data):
    profile = exits.ExitProfile.from_dict(data["profile"])
    return _dc_replace(profile, horizon="swing") if profile.horizon == MULTI_SLEEVE else profile


def _evaluate_profile(db_path, row, now):
    """Exit-profile evaluation (signal_core.exit_step) for a managed stock position over new completed 1m bars, then the
    latest fresh trade. Returns (decision or None, high_water, last_bar, exit_state JSON, (reduce qty, levels) or None).
    """
    data = json.loads(row["exit_state"])
    opened = datetime.fromisoformat(row["opened_at"])
    with _reader(db_path) as reader:
        context = _profile_context(reader, row, data, now)
    trade, bars = _new_bars(db_path, row, now, opened, row["last_bar"])
    partial_sold = int(data.get("scale_out_partial") or 0)
    step = signal_core.exit_step(
        state=dict(data["state"], remaining_quantity=float(row["quantity"])), profile=_execution_profile(data),
        interval=data.get("interval") or "1m", overnight=overnight_permitted(data), bars=bars, trade=trade,
        now=now, opened=opened, last_bar=row["last_bar"], session_close=_session_flatten_time,
        cost_allowance=context.pop("cost_allowance_per_unit"), scale_out_partial=partial_sold, **context)
    data["state"] = step.state.to_dict()
    if step.signal_exit_at:
        data["exit_signal_time"] = step.signal_exit_at.isoformat()
    if step.scale_out_partial != partial_sold:
        data["scale_out_partial"] = step.scale_out_partial
    return step.decision, step.state.high_water, step.last_bar, json.dumps(data), step.reduce


def _last_option_bid(db_path, row):
    """The last bid (local contract mark) or Webull position price on record for a held option, else None."""
    with _reader(db_path) as c:
        link = venues.linked(c, row["book"])
        if link:
            return next((p["price"] for p in json.loads(link["snapshot"]).get("position_details", ())
                         if p["symbol"] == row["code"]), None)
        held = c.execute("SELECT mark FROM contracts WHERE book=? AND code=?", (row["book"], row["code"])).fetchone() \
            if venues.exists(c, "contracts") else None
    return held[0] if held else None


def _exit_price(db_path, row, quotes, reason=None, now=None):
    return _exit_limit(db_path, row, quotes, reason, now)[0]


def _exit_limit(db_path, row, quotes, reason=None, now=None):
    """(sell limit or None, True when it had to come from a stale option price). A price-based exit needs a live
    quote; a forced exit, or the rest of one already under way, gets a bounded price from the last one on record.
    Works only from ``quotes`` and the database: the exit loop never waits for a quote source here."""
    now = now or datetime.now(UTC)
    chase = _chase(row)
    step = min(chase["count"], len(OPTION_STEPS) - 1) if chase else 0
    cent = Decimal(".01")
    if row["instrument"] == "option":
        forced = step > 0 or reason in FORCED_EXITS
        q = quotes.get(row["code"])
        live = _live_option_quote(q, now)
        if not live and not forced:
            return None, False   # a price-based exit never routes at a delayed or stale bid
        bid = risk_rules._dec((q or {}).get("bid") or 0)
        if not bid and not live:
            bid = risk_rules._dec(_last_option_bid(db_path, row) or 0)
        if not bid or bid < 0:
            return (cent if live and forced else None), not live
        cut = (OPTION_STEPS if live else STALE_OPTION_STEPS)[step]
        price = (bid * (1 - cut)).quantize(cent, rounding="ROUND_DOWN")
        return (max(price, cent) if forced else price), not live
    with _reader(db_path) as reader:
        trade = _last_trade(reader, row["code"])
    if not trade or trade["price"] is None:
        return None, False
    age = now.timestamp() * 1000 - trade["source_time_ms"]
    if not step and reason not in STOCK_TIME_EXITS and abs(age) > EXIT_QUOTE_MAX_AGE_MS:
        return None, False   # a price-based exit never sends a limit priced off a stale last print
    # Marketable sell limit for the Webull paper venue.
    return (Decimal(str(trade["price"])) * (1 - STOCK_STEPS[step])).quantize(cent, rounding="ROUND_DOWN"), False


def _recover_preparing_tickets(c):
    """Release Webull tickets that crashed before orders/place was entered; unconfirmed tickets stay fenced."""
    if not venues.exists(c, "tickets"):
        return
    now_iso = stamp(datetime.now(UTC))
    for ticket in c.execute("SELECT id, side FROM tickets WHERE status='preparing'").fetchall():
        # Never sent, so a refusal: "cancelled" is kept for what Webull reports, which can follow a partial fill.
        c.execute("UPDATE tickets SET status='rejected' WHERE id=? AND status='preparing'", (ticket["id"],))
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


def _route_exit(db_path, row, decision, quotes, submit, now, quantity=None, levels=0, *, job_id=None, dispatch=None,
                guard=None):
    """Claim the position (open -> exiting) and route exactly one SELL for the held quantity, or for
    ``quantity`` units when this is a scale-out (recorded as the position's pending reduce). With ``dispatch`` the
    Webull calls run on another thread, so a slow venue never stops the evaluation of other positions."""
    if row["status"] not in ("open", "unresolved_exit"):
        return None
    note = f"{decision.reason} at {decision.price}" if decision.price is not None else str(decision.reason)
    ref = uuid4().hex
    with transaction(db_path) as c:
        if guard is not None and not guard(c):
            return "outside_run"
        if decision.reason in ("momentum_rank_exit", "regime_exit", "signal_reversal") and venues.exists(c, "position_theses"):
            thesis = c.execute("SELECT min_hold_until FROM position_theses WHERE position_id=?", (row["id"],)).fetchone()
            if thesis and not exits.signal_exit_allowed(now, thesis[0]):
                return None
        claimed = c.execute(
            """UPDATE automation_positions SET status='exiting', exit_reason=?, exit_at=?, note=?,
               exit_attempts=exit_attempts+1 WHERE id=? AND status=? AND exit_attempts=?
               AND quantity=? AND exit_plan=? AND exit_state IS ? RETURNING exit_attempts""",
            (decision.reason, stamp(now), note, row["id"], row["status"], row["exit_attempts"],
             row["quantity"], row["exit_plan"], row.get("exit_state"))).fetchone()
        if not claimed:
            return None
        attempts = claimed[0]
        row = dict(c.execute("SELECT * FROM automation_positions WHERE id=?", (row["id"],)).fetchone())
        held = _held(c, row)
        qty = row["quantity"] if held is None else min(row["quantity"], held)
        if qty > 0 and row["instrument"] == "stock" and decision.reason == "signal_reversal":
            qty = _exit_quantity(c, row["run"], row["symbol"], qty)
            if not qty:
                _latch(c, row, decision.reason)
                _update(c, row["id"], "exiting", status="open", note="Working sell orders already reserve the position.")
                return "failed"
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
        elif row["instrument"] == "option" and decision.reason == "scale_out":
            if quantity is None or int(quantity) <= 0 or qty < 2:
                _update(c, row["id"], "exiting", status="open", exit_at=None, exit_attempts=max(0, attempts - 1),
                        note="Option scale-out skipped: requires at least 2 held contracts.")
                return "skipped"
            qty = min(int(quantity), qty - 1)
            sizing_cur = json.loads(row["sizing"]) if row.get("sizing") else {}
            sizing_cur["option_pending_trim"] = {"quantity": qty, "levels_done": int(levels or 1)}
            c.execute("UPDATE automation_positions SET sizing=? WHERE id=?", (json.dumps(sizing_cur), row["id"]))
            row = dict(row, sizing=json.dumps(sizing_cur))
        if qty == row["quantity"] or held is not None and qty == held:
            _latch(c, row, decision.reason)
        if qty <= 0:
            _update(c, row["id"], "exiting", status="closed", closed_at=stamp(now),
                    note="Nothing left to sell when the exit triggered.")
            _clear_exit_dispatch(c, row["id"])
            return "closed"
        if row["instrument"] == "stock" and row["venue"] == "local":
            order = submit_order(c, row["book"], row["code"], "sell", f"exit-{row['id']}-{ref}", qty, None)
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
    send = partial(_send_exit, db_path, row, decision, quotes, submit, now, qty, ref, note)
    if dispatch and row["venue"] == "webull":
        dispatch(send)
        return "submitting"
    return send()


def _send_exit(db_path, row, decision, quotes, submit, now, qty, ref, note):
    """Price and submit the SELL that ``_route_exit`` claimed under ``ref``."""
    attempts = row["exit_attempts"]
    try:
        limit, stale = _exit_limit(db_path, row, quotes, decision.reason, now)
        local_option = row["instrument"] == "option" and row["venue"] == "local"
        quote = quotes.get(row["code"]) if local_option else None
        if local_option:
            estimate = risk_rules._dec((quote or {}).get("bid"))
            if not estimate:
                estimate = risk_rules._dec(_last_option_bid(db_path, row))
            with transaction(db_path) as c:
                sizing = json.loads(c.execute("SELECT sizing FROM automation_positions WHERE id=?", (row["id"],)).fetchone()[0])
                request = sizing.get("exit_request") or {}
                request.update(requested_at=request.get("requested_at") or stamp(now), reason=decision.reason,
                               quantity=qty, limit=str(limit) if limit is not None else None,
                               valuation_estimate=str(estimate) if estimate is not None else None,
                               quote_time_ms=(quote or {}).get("quote_time_ms") or (quote or {}).get("time"))
                request.setdefault("initial_limit", request["limit"])
                c.execute("UPDATE automation_positions SET sizing=json_set(sizing,'$.exit_request',json(?)) "
                          "WHERE id=? AND status='exiting' AND json_extract(sizing,'$.exit_dispatch_ref')=?",
                          (json.dumps(request), row["id"], ref))
            if venues.local_option_exit_bid(quote, now, qty) is None:
                raise venues.NoExecutableOptionBid("No fresh executable bid for the local option exit.")
        if limit is None and decision.reason in FORCED_EXITS:
            with transaction(db_path) as c:
                _alert(c, row["id"], "no_exit_price", f"A mandatory {decision.reason} exit has no price on record yet; "
                       "it is retried until one arrives.", now)
        if limit is None or limit <= 0:
            raise ValueError("No executable exit price.")
        if stale:
            with transaction(db_path) as c:
                _alert(c, row["id"], "stale_exit", f"No live quote for a mandatory {decision.reason} exit; "
                       f"selling at {limit}, below the last known bid.", now)
        kwargs = {"protective": True, "position_id": row["id"]} if submit is venues.submit else {}
        if local_option and submit is venues.submit:
            kwargs.update(execution_quote=quote, execution_as_of=now)
        status, reason = submit(db_path, row["book"], row["code"], row["instrument"] == "option", "SELL", qty, limit,
                                ref, **kwargs)
    except venues.NoExecutableOptionBid as exc:
        with transaction(db_path) as c:
            if c.execute("""UPDATE automation_positions SET status='unresolved_exit', note=?,
                            sizing=json_remove(sizing,'$.exit_dispatch_ref') WHERE id=? AND status='exiting'
                            AND json_extract(sizing,'$.exit_dispatch_ref')=?""", (str(exc), row["id"], ref)).rowcount:
                _alert(c, row["id"], "exit_unresolved", "The local option exit awaits an executable bid. The contracts remain held.", now)
        return "unresolved_exit"
    except Exception as exc:
        with transaction(db_path) as c:
            ticket = c.execute("SELECT status FROM tickets WHERE id=?", (ref,)).fetchone()
            if ticket and ticket["status"] != "preparing":
                c.execute("""UPDATE automation_positions SET exit_ref=?, note=? WHERE id=? AND status='exiting'
                             AND exit_attempts=? AND json_extract(sizing,'$.exit_dispatch_ref')=?""",
                          (ref, f"{note}; checking the submitted ticket.", row["id"], attempts, ref))
                return "unconfirmed"
            if ticket and ticket["status"] == "preparing":
                c.execute("UPDATE tickets SET status='rejected' WHERE id=? AND status='preparing'", (ref,))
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
        if updated and local_option and status == "filled":
            c.execute("UPDATE automation_positions SET sizing=json_remove(sizing,'$.exit_alert') WHERE id=?", (row["id"],))
    if not updated:
        return status
    settled = _settle_exit(db_path, dict(row, status="exiting", exit_ref=ref, exit_order=None,
                                         exit_attempts=attempts), now, expected_ref=ref)
    return settled or status


AGREE_READS, AGREE_SECONDS = 3, 120.0


def _webull_held(c, row):
    """Units of this contract held, from an account read that began after the last failed exit, or None when that is
    unproven (no such read, a working order, or another managed position on the same code). Fewer units than managed,
    zero included, are believed only once reads agree: one bad reply must never shrink or drop protection."""
    link = venues.linked(c, row["book"])
    data = json.loads(link["snapshot"]) if link else {}
    seen = data.get("positions_at")
    if not seen or not row["exit_at"] or \
            datetime.fromisoformat(seen) <= datetime.fromisoformat(row["exit_at"]) or \
            venues.remote_order_open(data, row["code"], row["instrument"] == "option") or \
            c.execute("""SELECT 1 FROM automation_positions WHERE book=? AND code=? AND id<>?
                         AND status IN ('pending','open','exiting','error','unresolved_exit')""",
                      (row["book"], row["code"], row["id"])).fetchone():
        return None
    held = int(sum(Decimal(str(p["shares"])) for p in data.get("position_details", ()) if p["symbol"] == row["code"]))
    if held >= row["quantity"]:
        c.execute("UPDATE automation_positions SET sizing=json_remove(sizing,'$.exit_reads') WHERE id=?", (row["id"],))
        return held
    return held if reads_agree(c, row["id"], held, seen) else None


def reads_agree(c, position_id, held, seen):
    """Count consecutive account reads (``seen`` is when each began) that show the same holding. True after AGREE_READS
    of them over AGREE_SECONDS; a different holding or a longer gap between two reads starts over."""
    [stored] = c.execute("SELECT json_extract(sizing,'$.exit_reads') FROM automation_positions WHERE id=?",
                         (position_id,)).fetchone()
    reads = json.loads(stored) if stored else None
    gap = (datetime.fromisoformat(seen) - datetime.fromisoformat(reads["last"])).total_seconds() if reads else 0
    if not reads or reads["held"] != held or gap > AGREE_SECONDS:
        reads = {"held": held, "first": seen, "last": seen, "reads": 1}
    elif gap > 0:
        reads.update(last=seen, reads=reads["reads"] + 1)
    c.execute("UPDATE automation_positions SET sizing=json_set(sizing,'$.exit_reads',json(?)) WHERE id=?",
              (json.dumps(reads), position_id))
    span = datetime.fromisoformat(reads["last"]) - datetime.fromisoformat(reads["first"])
    return reads["reads"] >= AGREE_READS and span.total_seconds() >= AGREE_SECONDS


def _recover_error(db_path, row, now):
    """An error position stays with the exit engine: closed when its shares were sold outside the engine, otherwise
    reopened every ERROR_RETRY_SECONDS (FORCED_RETRY_SECONDS for a mandatory exit) so the exit is evaluated and routed
    again (attempts are already at MAX_EXIT_ATTEMPTS, so one more failure returns it to error). Never abandoned, never
    adopted by strategy sells."""
    forced = row["exit_reason"] in FORCED_EXITS or (_chase(row) or {}).get("count") or _mandatory_exit(db_path, row, now)
    with transaction(db_path) as c:
        held = _held(c, row)
        if held is None:
            held = _webull_held(c, row)
            if held is not None and 0 < held < row["quantity"]:
                _update(c, row["id"], "error", quantity=held)
        if held == 0:
            _update(c, row["id"], "error", status="closed", closed_at=stamp(now), exit_reason="position_closed",
                    note="Closed outside the exit engine after a failed exit (manual order).")
            write_off_unanswered(c, row["id"])
            _clear_exit_dispatch(c, row["id"])
            return "closed"
        if row["exit_at"] and (now - datetime.fromisoformat(row["exit_at"])).total_seconds() < (
                FORCED_RETRY_SECONDS if forced else ERROR_RETRY_SECONDS):
            return None
        note = f"Retrying the failed exit ({row['exit_reason'] or 'exit'}); last: {row['note'] or ''}"[:400]
        if _update(c, row["id"], "error", status="open", note=note):
            _clear_exit_dispatch(c, row["id"])
            return "error_retry"
        return None


def monitor_exits(db_path, *, now=None, option_quotes=None, submit=None, dispatch=None):
    """One Tier 1 pass over managed positions: activate fills, settle exits, evaluate stops/targets/time and
    force-flatten 0DTE from 15:30 ET. Called every few seconds by the backend engine task. Returns events."""
    now = now or datetime.now(UTC)
    submit = submit or venues.submit
    with _reader(db_path) as reader:
        if not venues.exists(reader, "automation_positions"):
            return []
        rows = [dict(r) for r in reader.execute(
            """SELECT * FROM automation_positions WHERE status IN ('pending', 'open', 'exiting', 'error', 'unresolved_exit')
               ORDER BY created_at""")]
    events = []
    active = []
    for row in rows:
        try:
            if row["status"] == "error":
                result = _recover_error(db_path, row, now)
                if result == "error_retry":
                    with _reader(db_path) as reader:       # the recovery may have resized the position
                        row = dict(reader.execute("SELECT * FROM automation_positions WHERE id=?",
                                                  (row["id"],)).fetchone())
                    if row["status"] == "open":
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
                    if result in ("partial", "reprice"):
                        with _reader(db_path) as reader:
                            row = dict(reader.execute("SELECT * FROM automation_positions WHERE id=?",
                                                      (row["id"],)).fetchone())
                        if row["status"] == "open" and _chase(row):
                            active.append(row)   # protect the remainder in this same pass
                elif row["exit_at"] and _exit_waited(row, now) >= STALE_ALERT_SECONDS:
                    with transaction(db_path) as c:
                        said = c.execute("SELECT json_extract(sizing,'$.exit_alert.code') FROM automation_positions WHERE id=?",
                                         (row["id"],)).fetchone()[0]
                        if said not in ("exit_unconfirmed", "exit_unresolved"):     # they say what is wrong
                            _alert(c, row["id"], "exit_stuck", "An exit order has had no confirmed result for over "
                                   "2 minutes; check the paper orders.", now)
            else:
                if row["exit_at"] and (now - datetime.fromisoformat(row["exit_at"])).total_seconds() < EXIT_RETRY_SECONDS:
                    continue
                active.append(row)
        except Exception:
            events.append((row["id"], "error"))
    quotes = _option_quotes(db_path, sorted({r["code"] for r in active if r["instrument"] == "option"}), option_quotes)
    for row in active:
        try:
            if row["status"] == "unresolved_exit":
                if venues.local_option_exit_bid(quotes.get(row["code"]), now, row["quantity"]) is not None:
                    decision = risk_rules.ExitDecision("exit", row["exit_reason"], None, row["high_water"])
                    events.append((row["id"], row["exit_reason"], _route_exit(db_path, row, decision, quotes, submit, now)))
                continue
            with _reader(db_path) as reader:
                held = _held(reader, row)
                live = _live_option_quote(quotes.get(row["code"]), now) if row["instrument"] == "option" else \
                    fresh_trade(reader, row["code"], now, datetime.fromisoformat(row["opened_at"])) is not None
            _watch_quote(db_path, row, now, live)
            if held is not None and held < row["quantity"]:
                with transaction(db_path) as c:
                    if held == 0:
                        _update(c, row["id"], "open", status="closed", closed_at=stamp(now), exit_reason="position_closed",
                                note="Closed outside the exit engine (strategy sell or manual order).")
                        events.append((row["id"], "closed"))
                        continue
                    _update(c, row["id"], "open", quantity=held)
                row["quantity"] = held
            chase = _chase(row)
            if chase:
                chase = _supersede(db_path, row, chase, now)
                # A stop that never reached the venue still needs a live price; without one it waits, latched.
                priced = live or chase["count"] or chase["reason"] in (
                    FORCED_EXITS if row["instrument"] == "option" else STOCK_TIME_EXITS)
                if priced and _venue_open(row, now):
                    decision = risk_rules.ExitDecision("exit", chase["reason"], None, row["high_water"])
                    events.append((row["id"], chase["reason"], _route_exit(db_path, row, decision, quotes, submit, now,
                                                                           dispatch=dispatch)))
                continue
            forced = _multi_forced_reason(db_path, row, now)
            if forced and _venue_open(row, now):
                decision = risk_rules.ExitDecision("exit", forced, None, row["high_water"])
                events.append((row["id"], forced, _route_exit(db_path, row, decision, quotes, submit, now,
                                                               dispatch=dispatch)))
                continue
            if row.get("exit_state") and row["instrument"] == "stock":
                decision, water, last_bar, state_json, reduce = _evaluate_profile(db_path, row, now)
                if (water, last_bar, state_json) != (row["high_water"], row["last_bar"], row["exit_state"]):
                    with transaction(db_path) as c:
                        saved = c.execute("""UPDATE automation_positions SET high_water=?,last_bar=?,exit_state=?
                            WHERE id=? AND status='open' AND exit_state=?""",
                                          (water, last_bar, state_json, row["id"], row["exit_state"])).rowcount
                        if saved and decision is not None:
                            _latch(c, row, decision.reason)     # the bar that triggered it is consumed here
                    if not saved:
                        continue  # A broker fill can resize protection between evaluation and persistence.
                    row = dict(row, high_water=water, last_bar=last_bar, exit_state=state_json)
                if decision is not None and _venue_open(row, now):
                    events.append((row["id"], decision.reason, _route_exit(
                        db_path, row, decision, quotes, submit, now,
                        quantity=reduce[0] if reduce else None, levels=reduce[1] if reduce else 0,
                        dispatch=dispatch)))
                continue
            decision, water, last_bar = _evaluate(db_path, row, now, quotes)
            if (water, last_bar) != (row["high_water"], row["last_bar"]):
                with transaction(db_path) as c:
                    if _update(c, row["id"], "open", high_water=water, last_bar=last_bar) and decision is not None \
                            and decision.action == "exit":
                        _latch(c, row, decision.reason)
            if decision is not None and row["instrument"] == "option" and decision.action == "hold" and decision.reason == "breakeven_ratchet":
                # Single-contract breakeven ratchet: commit stop + level atomically without routing a sell.
                plan_dict = json.loads(row["exit_plan"])
                changed = False
                if int(plan_dict.get("scaled_levels_done") or 0) < int(getattr(decision, "levels_done", 0)):
                    plan_dict["scaled_levels_done"] = int(decision.levels_done)
                    changed = True
                if decision.active_stop is not None:
                    old_stop = float(plan_dict.get("stop_loss") or 0.0)
                    is_long = plan_dict.get("side", "long") == "long"
                    new_stop = max(old_stop, float(decision.active_stop)) if is_long else min(old_stop or float(decision.active_stop), float(decision.active_stop))
                    if new_stop != old_stop:
                        plan_dict["stop_loss"] = round(new_stop, 4)
                        changed = True
                if changed:
                    with transaction(db_path) as c:
                        c.execute("UPDATE automation_positions SET exit_plan=? WHERE id=? AND status='open'",
                                  (json.dumps(plan_dict), row["id"]))
                    row = dict(row, exit_plan=json.dumps(plan_dict))
                continue
            if decision is not None and decision.action == "reduce" and getattr(decision, "reduce_quantity", None) and _venue_open(row, now):
                events.append((row["id"], decision.reason, _route_exit(
                    db_path, row, decision, quotes, submit, now,
                    quantity=int(decision.reduce_quantity), levels=int(getattr(decision, "levels_done", 1)),
                    dispatch=dispatch)))
            elif decision is not None and decision.action == "exit" and _venue_open(row, now):
                events.append((row["id"], decision.reason, _route_exit(db_path, row, decision, quotes, submit, now,
                                                                       dispatch=dispatch)))
        except Exception:
            events.append((row["id"], "error"))
    return events


class _QuoteReader:
    """Latest option quotes for the exit loop, read on a worker thread at protective priority. A slow quote source
    leaves rows that _live_option_quote then rejects by age; it never holds up stocks, time exits or fills."""

    def __init__(self, db_path, submit):
        self.db_path, self.submit, self.rows, self.job = db_path, submit, {}, None

    def __call__(self, codes):
        clock = _time.monotonic()
        due = [c for c in codes if clock - _option_polled.get(c, -OPTION_POLL_SECONDS) >= OPTION_POLL_SECONDS]
        if due and (self.job is None or self.job.done()):
            _option_polled.update(dict.fromkeys(due, clock))
            self.job = self.submit(self._read, due)
        self.rows = {code: row for code, row in self.rows.items() if code in codes}
        return dict(self.rows)

    def _read(self, codes):
        with venues.webull.priority(venues.webull.PROTECTIVE):
            self.rows = {**self.rows, **option_chain.quotes(self.db_path, codes)}


_exit_work = set()      # futures of exit passes, Webull exit orders and quote reads that have not finished


def _track_work(pool):
    """``pool.submit`` that remembers each job until it ends, for finish_exit_work."""
    def submit(job, *args, **kwargs):
        future = pool.submit(job, *args, **kwargs)
        _exit_work.add(future)
        future.add_done_callback(_exit_work.discard)
        return future
    return submit


def finish_exit_work(timeout):
    """Block for at most ``timeout`` seconds until the exit work already under way has ended; True when it has. Call it
    off the event loop, after cancelling run_exit_engine and before closing the Webull lanes."""
    return not wait(list(_exit_work), timeout=max(0, timeout)).not_done


async def run_exit_engine(db_path, interval=2.0, on_events=None):
    """Backend task (main.py lifespan). Never runs in the browser. ``on_events`` (optional) receives each pass's
    events, e.g. for the live verification tool; without it the behavior is unchanged. When it stops, orders that
    have not started are dropped unsent and later ones are refused; startup recovery then retries those positions."""
    import logging
    orders = ThreadPoolExecutor(max_workers=4, thread_name_prefix="exit-orders")
    reads = ThreadPoolExecutor(max_workers=1, thread_name_prefix="exit-quotes")
    passes = ThreadPoolExecutor(max_workers=1, thread_name_prefix="exit-pass")
    quotes, evaluate = _QuoteReader(db_path, _track_work(reads)), _track_work(passes)
    try:
        while True:
            try:
                events = await asyncio.wrap_future(evaluate(monitor_exits, db_path, option_quotes=quotes,
                                                            dispatch=_track_work(orders)))
                if on_events is not None:
                    on_events(events)
            except Exception:
                logging.getLogger(__name__).exception("Automation exit engine pass failed")
            await asyncio.sleep(interval)
    finally:
        for pool in (passes, orders, reads):
            pool.shutdown(wait=False, cancel_futures=True)


# --- State --------------------------------------------------------------------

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


def _held_news_note(run, policy, ticker, positions):
    """Held-position news watch status (news_watch.py) for a symbol this run holds, else None. Memory only."""
    held = [p for p in positions if p["symbol"] == ticker and p["status"] in ("open", "exiting")]
    if not held or run["replay_start"] is not None:
        return None
    note = {"symbol": ticker, "material": False, "reason": "", "checked_at": None}
    if policy["news_mode"] == "off":
        return dict(note, reason="News is off for this run (Advanced settings).")
    if not news_watch.enabled():
        return dict(note, reason="The held-position news watch is turned off on the backend.")
    if not news_watch.news.configured():
        return dict(note, reason="News is not configured on the backend.")
    found = []
    for position in held:
        verdict = news_watch.status(ticker, _position_direction(position), position["opened_at"])
        if verdict:
            profile = (position["exit_profile"] or {}).get("profile") if position["instrument"] == "stock" else None
            reacts = bool(profile) and profile.get("event_exit") in ("tighten", "flatten")
            found.append((verdict, profile["event_tighten_atr"] if reacts else None))
    if not found:
        return dict(note, reason="No news verdict yet. Only headlines published after this position opened are checked.")
    order = ("quiet", "favorable", "expired", "upcoming", "active")
    verdict, atr = max(found, key=lambda f: (f[1] is not None, order.index(f[0]["state"]), f[1] or 0))
    note.update(checked_at=verdict["checked_at"], material=verdict["material"])
    if verdict["state"] == "quiet":
        return dict(note, reason="Recent news was judged not material to this position.")
    if verdict["state"] == "favorable":
        return dict(note, reason="Material good news: it does not change the stop.")
    kind = "Material bad news" if verdict["effect"] == "adverse" else "Material news"
    if atr is None:
        return dict(note, reason=f"{kind}, but this position's exit rule does not react to news.")
    until, today = risk_rules.to_eastern(verdict["until"]), risk_rules.to_eastern(datetime.now(UTC)).date()
    until = until.strftime("%H:%M ET" if until.date() == today else "%H:%M ET on %b %d")
    if verdict["state"] == "expired":
        return dict(note, reason=f"{kind} acted on the stop until {until}. The stop does not move back and the normal "
                                 "exit rules continue.")
    start = "from the open " if verdict["state"] == "upcoming" else ""
    return dict(note, reason=f"{kind}: {start}until {until} the stop is kept within {atr:g} ATR of the last 1-minute "
                             "close.")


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
        positions = [_public_position(row) for row in connection.execute(
            """SELECT * FROM automation_positions WHERE run=?
               AND status IN ('pending','open','exiting','error','unresolved_exit') ORDER BY created_at DESC""", (run_id,))]
        exits = [_public_position(row) for row in connection.execute(
            """SELECT * FROM automation_positions WHERE run=? AND status IN ('closed','cancelled')
               ORDER BY created_at DESC LIMIT 20""", (run_id,))]
    if cfg:
        policy = dict(strategy=cfg["strategy"], news_mode=cfg["news_mode"], ignore_news=cfg["ignore_news"],
                      supervisor=cfg["supervisor"], allow_0dte=cfg["allow_0dte"],
                      chart_image=cfg["chart_image"], risk_overrides=cfg["risk_overrides"],
                      horizon=cfg.get("horizon"), horizon_mode=cfg.get("horizon_mode", "pinned"),
                      automation_mode=cfg["automation_mode"], legacy_mode=cfg["legacy_mode"],
                      allow_overnight=overnight_permitted(cfg),
                      option_expiry_cutoff=cfg.get("option_expiry_cutoff"),
                      small_portfolio_options_override=bool(cfg.get("small_portfolio_options_override", False)),
                      universe=cfg.get("universe"),
                      exit_profile=cfg.get("exit_profile"),
                      gate_acknowledged=cfg.get("gate_acknowledged"), params=cfg.get("params"),
                      selection=cfg.get("selection"), ai_review=any(m[1] == "openai" for m in members))
        if cfg.get("horizon") == MULTI_SLEEVE:
            policy.update(multi_day_options_sleeve=cfg["multi_day_options_sleeve"],
                          ai_target_advisor_enabled=cfg["ai_target_advisor_enabled"])
    else:
        mode = members[0][1] if members else None
        legacy = news.resolve_news_mode(None, None)
        policy = dict(strategy="ai" if mode in ("openai", None) else mode, news_mode=legacy,
                      ignore_news=legacy == "off", supervisor=False, allow_0dte=False,
                      chart_image=False, risk_overrides={}, horizon=None, horizon_mode="pinned",
                      automation_mode="legacy", legacy_mode=True,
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
    selection_context = strategy_selection.run_context(connection, run_id) if auto else None
    for ticker in ordered_tickers:
        mode = mode_by_ticker[ticker]
        record = signals.get(ticker) or {}
        item = {"symbol": ticker, "mode": mode, "scanner_managed": ticker in managed_symbols,
                "focus": focus_map.get(ticker, universe.default_focus_for(ticker)),
                "category": universe.category_for(ticker),
                "in_position": ticker in held_symbols,
                "signal": signals.get(ticker),
                "sizing": record.get("option_sizing") or record.get("sizing"),
                "news": _news_note(policy, mode, latest_news.get(ticker)),
                "held_news": _held_news_note(run, policy, ticker, positions)}
        if auto:
            item["selection"] = strategy_selection.public(strategy_selection.current(None, run_id, ticker,
                                                                                     connection=connection),
                                                          selection_context)
        symbols.append(item)
    gates = next((p["gates"] for p in positions), None)
    sizing = next((p["sizing"] for p in positions), None)
    news_used = [s["symbol"] for s in symbols if s["news"].get("used")]
    level = risk_level(connection, run["book"]) if venues.exists(connection, "paper_risk") else "balanced"
    state = dict(policy, symbols=symbols, scanner_membership=membership, signals={s["symbol"]: s["signal"] for s in symbols}, positions=positions,
                 flat=venues.automation_flat(connection, run["book"]) if cfg and run["replay_start"] is None else None,
                 news_used=news_used,
                 exits=exits, flatten_at=flatten[0] if flatten else None, gates=gates, sizing=sizing,
                 risk_level=level, risk_effective=effective_risk(policy["risk_overrides"], level))
    if cfg and cfg.get("horizon") == MULTI_SLEEVE and run["replay_start"] is None:
        from . import daily_history_sync
        state["multi_sleeve_status"] = daily_history_sync.multi_sleeve_readiness(connection, run)
    if cfg and cfg.get("strategy") == HIGH_RISK_INTRADAY_STRATEGY:
        hr_resolved = legacy_intraday.resolve_config(cfg.get("params")).to_dict()
        state["high_risk_intraday"] = hr_resolved
        policy["high_risk_intraday"] = hr_resolved
    # run["strategy"] stays the stored strategy id (the desk labels it); the chosen name is run["strategy_name"].
    run_policy = {("strategy_name" if k == "strategy" else k): v for k, v in policy.items()}
    return {"run": run_policy, "state": state}
