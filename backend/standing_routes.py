"""Owner controls and read-only history for standing paper automation."""
from datetime import UTC, datetime
import json
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from . import auth, exits, paper_automation as pa, risk, run_pause, standing, strategy_selection, universe, venues
from .paper import stamp, transaction
from .pause_routes import _call, _db, _run_write

router = APIRouter(prefix="/api")
Ticker = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9.-]{0,15}$")]
Name = Annotated[str, Field(min_length=1, max_length=60, pattern=r"\S")]
Book = UUID | Literal["live"]
Fraction = Annotated[float, Field(ge=.001, le=.10)]


class SettingsEdit(BaseModel):
    model_config = {"extra": "forbid"}
    expected_version: Annotated[int, Field(ge=1)] | None = None
    symbols: list[Ticker] | None = Field(default=None, min_length=1, max_length=universe.MAX_RUN_SYMBOLS)
    universe: dict | None = None
    horizon_mode: Literal["auto", "pinned"] | None = None
    horizon: Literal["scalp", "intraday", "swing", "multi_sleeve"] | None = None
    allow_overnight: bool | None = None
    option_expiry_cutoff: Literal["day_before"] | None = None
    small_portfolio_options_override: bool | None = None
    interval: pa.Interval | None = None
    risk_level: Literal["conservative", "balanced", "aggressive"] | None = None
    options: bool | None = None
    mixed: bool | None = None
    ai_review: bool | None = None
    daily_loss: Fraction | None = None
    account_daily_loss: Fraction | None = None
    max_positions: Annotated[int, Field(ge=1, le=5)] | None = None
    max_position_pct: Annotated[float, Field(ge=.01, le=.20)] | None = None
    pre_open_minutes: Annotated[int, Field(ge=0, le=60)] | None = None
    max_daily_switches: Annotated[int, Field(ge=0, le=5)] | None = None
    swing_min_sessions: Annotated[int, Field(ge=1, le=20)] | None = None
    intraday_hold_to_close: bool | None = None
    expectancy_margin: Annotated[float, Field(ge=.01, le=1)] | None = None
    fit_margin: Annotated[float, Field(ge=.01, le=.50)] | None = None


class SaveTemplate(BaseModel):
    name: Name
    run: UUID


class RenameTemplate(BaseModel):
    name: Name


class StartTemplate(BaseModel):
    book: Book
    webull_paper: bool


def _profile_write(request, profile):
    from .main import require_local_dashboard
    require_local_dashboard(request)
    try:
        auth.require_profile_write(_db(request), profile, request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error


def _require_fixed_evidence(db, saved, changes):
    """AS5-1: a fixed-strategy run trades its one strategy on every symbol, so an edit that adds symbols or moves the
    horizon or interval meets the same evidence check as a start. Added symbols are checked; a new horizon or interval
    checks them all. Auto runs re-select per ticker after any edit. Bounded scorecard reads, before the write lock.
    Returns True when it checked, so the caller can refuse the save if the settings moved before the lock (AC8-2)."""
    horizon_change = changes.get("horizon")
    multi = saved.get("horizon") == pa.MULTI_SLEEVE
    if (horizon_change is not None and (horizon_change == pa.MULTI_SLEEVE) != multi) or (
            multi and changes.get("horizon_mode") == "auto"):
        raise ValueError("Changing to or from Multi-Sleeve requires starting a new run.")
    if multi or saved.get("selection") or not {"symbols", "universe", "horizon", "interval"} & changes.keys():
        return False
    if changes.get("universe") is not None:
        symbols = universe.resolve_universe(changes["universe"])["symbols"]
    else:
        symbols = changes.get("symbols") or saved.get("symbols") or []
    horizon = changes.get("horizon") or saved.get("horizon")
    interval = changes.get("interval") or saved.get("interval")
    moved = horizon != saved.get("horizon") or interval != saved.get("interval")
    targets = symbols if moved else [t for t in symbols if t not in set(saved.get("symbols") or ())]
    # AC8-1: older saved settings carry only the run's mode. AC9-1: a fixed run with no readable strategy refuses only
    # an edit that has something to check, so removals and unchanged full-form saves still go through.
    strategy = saved.get("strategy") or ("ai" if saved.get("mode") == "openai" else saved.get("mode"))
    if targets and not strategy:
        raise ValueError("This automation's strategy could not be read, so new symbols or a new horizon cannot be "
                         "checked against its evidence. Start a new run instead.")
    from .recommend import require_acknowledgement
    for ticker in targets:
        try:
            require_acknowledgement(db, ticker, horizon, strategy, interval, None)
        except ValueError as error:
            raise ValueError(f"{str(error).split(' Set gate_acknowledged')[0]} Start a new run to acknowledge it, or "
                             "keep the current settings.") from None
    return True


def update_settings(db, run_id, edit, now=None):
    now = now or datetime.now(UTC)
    changes = edit.model_dump(exclude_unset=True)
    expected = changes.pop("expected_version", None)
    with pa._reader(db) as c:
        book = pa._run(c, run_id)["book"]
        checked_version, current = standing.settings(c, run_id)
        current = current or standing.snapshot_settings(c, run_id)
    checked = _require_fixed_evidence(db, current, changes)
    with venues.entry_dispatch_lock(db, book), transaction(db) as c:
        run = pa._run(c, run_id)
        if not run["enabled"] or run["replay_start"] is not None:
            raise ValueError("Choose an enabled standing paper automation.")
        version, saved = standing.settings(c, run_id)
        if checked and version != checked_version:
            # AC8-2: the evidence was checked against settings another save has since replaced.
            raise ValueError("Automation settings changed. Reload the latest version before saving.")
        if not version:
            saved = standing.snapshot_settings(c, run_id)
            version = standing.record_version(c, run_id, saved, now)
        if expected is not None and version != expected:
            raise ValueError("Automation settings changed. Reload the latest version before saving.")
        if not changes:
            return {"version": version, "settings": saved}
        if run_pause._pending_webull(c, run_id):
            raise ValueError("Resolve pending Webull entries before editing this automation.")
        next_settings = {**saved, **{key: value for key, value in changes.items() if value is not None}}
        for key in ("daily_loss", "account_daily_loss", "max_positions", "max_position_pct"):
            if key in changes and changes[key] is None:
                next_settings.pop(key, None)
        if changes.get("horizon_mode") == "auto":
            if not saved.get("selection"):
                raise ValueError("Auto-horizon mode requires auto strategy selection.")
            next_settings["horizon_mode"] = "auto"
            next_settings["horizon"] = None
            next_settings["exit_profile"] = None
            if "allow_overnight" not in next_settings:
                next_settings["allow_overnight"] = True
            if "option_expiry_cutoff" not in next_settings:
                next_settings["option_expiry_cutoff"] = "day_before"
        elif changes.get("horizon") is not None:
            next_settings["horizon_mode"] = "pinned"
        if "universe" in changes and changes["universe"] is not None:
            resolved_u = universe.resolve_universe(changes["universe"])
            next_settings["universe"] = resolved_u
            next_settings["symbols"] = resolved_u["symbols"]
        if next_settings == saved:
            return {"version": version, "settings": saved}
        symbols = next_settings["symbols"]
        if len(set(symbols)) != len(symbols):
            raise ValueError("Choose distinct symbols.")
        horizon_mode = next_settings.get("horizon_mode") or ("auto" if saved.get("horizon_mode") == "auto" else "pinned")
        horizon, interval = next_settings.get("horizon"), next_settings["interval"]
        intervals = ("1d",) if horizon == pa.MULTI_SLEEVE else exits.HORIZON_INTERVALS.get(horizon)
        if horizon_mode != "auto" and intervals and interval not in intervals:
            raise ValueError("Choose an interval supported by this time horizon.")
        if next_settings.get("allow_overnight") is True and pa.overnight_disabled_by_env():
            raise ValueError(pa.OVERNIGHT_REFUSAL)
        if horizon_mode != "auto" and horizon != saved.get("horizon"):
            profile = exits.default_profile(horizon).to_dict() if horizon else None
            check_cfg = {"exit_profile": profile}
            if "allow_overnight" in next_settings:
                check_cfg["allow_overnight"] = next_settings["allow_overnight"]
            if profile and pa._overnight_refusal(check_cfg):
                raise ValueError(pa.OVERNIGHT_REFUSAL)
            next_settings["exit_profile"] = profile
        if not saved.get("selection") and "ai_review" in changes and changes["ai_review"] != saved["ai_review"]:
            raise ValueError("Legacy fixed strategies retain their original review mode.")
        review = next_settings["ai_review"]
        if (next_settings["options"] or next_settings["scanner"] or next_settings["supervisor"]) and not review:
            raise ValueError("Options, scanner and supervisor settings require AI trade review.")
        if next_settings["mixed"] and not next_settings["options"]:
            raise ValueError("Mixed mode requires options.")
        if next_settings["options"]:
            next_settings["option_expiry_cutoff"] = "day_before"
        mode = ("openai" if review else pa.AUTO) if saved.get("selection") else saved["mode"]
        next_settings["mode"] = mode
        switch = c.execute("SELECT managed_json FROM scanner_membership WHERE run=?", (run_id,)).fetchone()
        managed = [ticker for ticker in json.loads(switch[0]) if ticker not in symbols] if switch else []
        active_symbols = symbols + managed
        if len(active_symbols) > universe.MAX_RUN_SYMBOLS:
            raise ValueError("The manual and scanner symbols exceed the run limit.")
        held = {row[0] for row in c.execute("""SELECT symbol FROM automation_positions WHERE run=?
                    AND status IN ('pending','open','exiting','error')""", (run_id,))}
        if held - set(active_symbols):
            raise ValueError("Keep symbols with managed positions until their exits finish.")
        run_pause._cancel_entries(c, run_id, "Automation settings changed before the entry filled.")
        c.execute("UPDATE paper_automation_runs SET symbol=?,interval=?,resumed_at=? WHERE id=?",
                  (symbols[0], interval, stamp(now), run_id))
        if switch:
            c.execute("UPDATE scanner_membership SET managed_json=? WHERE run=?", (json.dumps(managed), run_id))
        c.execute("DELETE FROM run_symbols WHERE run=?", (run_id,))
        c.executemany("INSERT INTO run_symbols VALUES (?,?,?)", [(run_id, ticker, mode) for ticker in active_symbols])
        for table, enabled in (("option_runs", next_settings["options"]), ("mixed_runs", next_settings["mixed"])):
            c.execute(f"DELETE FROM {table} WHERE run=?", (run_id,))
            if enabled:
                c.execute(f"INSERT INTO {table} VALUES (?)", (run_id,))
        c.execute("UPDATE automation_run_settings SET horizon=?,exit_profile=?,ai_review=?,chart_image=? WHERE run=?",
                  (horizon, json.dumps(next_settings["exit_profile"]) if next_settings.get("exit_profile") else None,
                   int(review), int(next_settings.get("chart_image", False) and review), run_id))
        risk.risk_level(c, book, next_settings["risk_level"])
        run_pause._reseed(c, run_id, active_symbols)
        version = standing.record_version(c, run_id, next_settings, now)
    strategy_selection.SUPERVISOR.drop(run_id, cancel=True)
    strategy_selection.forget(run_id)
    return {"version": version, "settings": next_settings}


@router.put("/paper/automation/{run_id}/settings")
def edit_run(run_id: UUID, edit: SettingsEdit, request: Request):
    _run_write(request, run_id)
    return _call(update_settings, _db(request), str(run_id), edit)


@router.get("/paper/automation/{run_id}/history")
def run_history(run_id: UUID, request: Request):
    _run_write(request, run_id)
    with pa._reader(_db(request)) as c, c:
        c.execute("BEGIN")
        run = _call(pa._run, c, str(run_id))
        version, settings = standing.settings(c, str(run_id))
        return {**standing.history(c, run), "version": version, "settings": settings}


@router.post("/profiles/{profile}/automation/pause-all")
def pause_all(profile: UUID, request: Request):
    key = str(profile)
    _profile_write(request, key)
    with pa._reader(_db(request)) as c:
        runs = c.execute("""SELECT r.id FROM paper_automation_runs r JOIN paper_portfolios p ON p.id=r.book
                            WHERE p.profile_id=? AND r.enabled=1 AND r.replay_start IS NULL""", (key,)).fetchall()
    results = []
    for (run,) in runs:
        try:
            run_pause.pause(_db(request), run)
            results.append({"run": run, "paused": True})
        except ValueError as error:
            results.append({"run": run, "paused": False, "reason": str(error)})
    return {"runs": results}


@router.get("/profiles/{profile}/automation/templates")
def templates(profile: UUID, request: Request):
    key = str(profile)
    _profile_write(request, key)
    with pa._reader(_db(request)) as c:
        rows = c.execute("SELECT id,name FROM standing_templates WHERE profile=? ORDER BY name LIMIT 100", (key,))
        return {"templates": [dict(row) for row in rows]}


@router.post("/profiles/{profile}/automation/templates", status_code=201)
def save_template(profile: UUID, body: SaveTemplate, request: Request):
    key, run_id = str(profile), str(body.run)
    _profile_write(request, key)
    _run_write(request, run_id)
    with transaction(_db(request)) as c:
        run = _call(pa._run, c, run_id)
        if standing._profile(c, run["book"]) != key or run["replay_start"] is not None:
            raise HTTPException(404, "Standing paper automation not found.")
        name = body.name.strip()
        if c.execute("SELECT 1 FROM standing_templates WHERE profile=? AND name=?", (key, name)).fetchone():
            raise HTTPException(409, "That template name already exists.")
        _, saved = standing.settings(c, run_id)
        saved = saved or standing.snapshot_settings(c, run_id)
        saved.pop("webull_paper", None)
        identifier = uuid4().hex
        c.execute("INSERT INTO standing_templates VALUES (?,?,?,?)", (identifier, key, name, json.dumps(saved)))
    return {"id": identifier, "name": name}


@router.put("/profiles/{profile}/automation/templates/{template}")
def rename_template(profile: UUID, template: UUID, body: RenameTemplate, request: Request):
    key, identifier, name = str(profile), template.hex, body.name.strip()
    _profile_write(request, key)
    with transaction(_db(request)) as c:
        if c.execute("SELECT 1 FROM standing_templates WHERE profile=? AND name=? AND id<>?",
                     (key, name, identifier)).fetchone():
            raise HTTPException(409, "That template name already exists.")
        if not c.execute("UPDATE standing_templates SET name=? WHERE profile=? AND id=?",
                         (name, key, identifier)).rowcount:
            raise HTTPException(404, "Template not found.")
    return {"id": identifier, "name": name}


@router.delete("/profiles/{profile}/automation/templates/{template}", status_code=204)
def delete_template(profile: UUID, template: UUID, request: Request):
    key = str(profile)
    _profile_write(request, key)
    with transaction(_db(request)) as c:
        if not c.execute("DELETE FROM standing_templates WHERE profile=? AND id=?", (key, template.hex)).rowcount:
            raise HTTPException(404, "Template not found.")


@router.post("/profiles/{profile}/automation/templates/{template}/start", status_code=201)
def start_template(profile: UUID, template: UUID, body: StartTemplate, request: Request):
    key, book = str(profile), str(body.book)
    _profile_write(request, key)
    db = _db(request)
    try:
        auth.require_book_write(db, book, request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error
    with pa._reader(db) as c:
        row = c.execute("SELECT settings FROM standing_templates WHERE profile=? AND id=?", (key, template.hex)).fetchone()
        if not row or standing._profile(c, book) != key:
            raise HTTPException(404, "Template or portfolio not found.")
    saved = json.loads(row[0])
    limits = {field: saved[field] for field in SettingsEdit.model_fields
              if field in saved and field not in ("symbols", "horizon", "interval", "options", "mixed", "ai_review",
                                                  "expected_version")}
    if saved.get("selection"):
        saved.pop("strategy", None)
        if saved.get("mode") == pa.AUTO:
            saved["mode"] = "sma"
    settings = _call(pa.AutomationStart.model_validate, {
        **saved, "book": book, "symbol": saved["symbols"][0], "webull_paper": body.webull_paper,
    })
    return _call(pa.start_automation, db, settings, standing_limits=limits, require_empty=True)
