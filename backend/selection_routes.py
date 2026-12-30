"""HTTP routes for Tier-2 per-ticker strategy selection (Prompt 78 E).

POST /api/automation/selection/preview              what a run would select (deterministic; ``ai`` runs the paid
                                                     check + pick now, only from an explicit owner button)
GET  /api/paper/automation/{run_id}/selection       current selection per ticker plus recent history
POST /api/paper/automation/{run_id}/selection/recheck  queue an owner "Re-check now" (Tier 2, non-blocking)
POST /api/paper/automation/{run_id}/selection/confirm  owner confirmation of a failing or untested proposal

Writes are guarded like the other automation writes (local dashboard origin plus run ownership).
"""

from __future__ import annotations

import asyncio
from contextlib import closing
import sqlite3
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from . import auth, strategy_selection, universe
from .decisions import Interval

router = APIRouter(prefix="/api")
Ticker = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9.-]{0,15}$")]


class PreviewRequest(BaseModel):
    book: UUID | Literal["live"] = "live"
    symbols: list[Ticker] = Field(min_length=1, max_length=universe.MAX_RUN_SYMBOLS)
    horizon: Literal["auto", "scalp", "intraday", "swing"] | None = None
    horizon_mode: Literal["auto", "pinned"] | None = None
    automation_mode: Literal["active", "legacy"] | None = None
    allow_overnight: bool = True
    focus: dict[Ticker, Literal["high", "normal", "low"]] | None = None
    interval: Interval = "1m"
    ai: bool = False


class RecheckRequest(BaseModel):
    symbol: Ticker | None = None


class ConfirmRequest(BaseModel):
    symbol: Ticker
    strategy: Annotated[str, Field(min_length=1, max_length=40)]
    # The proposal_key the owner reviewed; a proposal that changed since is refused (Prompt 97).
    proposal_key: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


def _db(request: Request):
    return request.app.state.feed.db_path


def _local(request: Request):
    from .main import require_local_dashboard
    require_local_dashboard(request)


def _run_write(request: Request, run_id):
    _local(request)
    try:
        auth.require_run_write(_db(request), str(run_id), request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from error


def _auto_run(db_path, run_id):
    """(run row, symbols) of an auto-selected run, else 404/409."""
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
        reader.row_factory = sqlite3.Row
        try:
            run = reader.execute("SELECT * FROM paper_automation_runs WHERE id = ?", (run_id,)).fetchone()
            settings = reader.execute("SELECT selection FROM automation_run_settings WHERE run = ?",
                                      (run_id,)).fetchone() if run else None
            symbols = [row[0] for row in reader.execute(
                "SELECT ticker FROM run_symbols WHERE run = ? ORDER BY rowid", (run_id,))] if run else []
        except sqlite3.OperationalError:
            run, settings, symbols = None, None, []
    if run is None:
        raise HTTPException(status_code=404, detail="Paper automation run not found.")
    if not settings or settings["selection"] != "auto":
        raise HTTPException(status_code=409, detail="This run uses a fixed strategy; strategy selection is off.")
    return run, symbols or [run["symbol"]]


@router.post("/automation/selection/preview")
async def selection_preview(body: PreviewRequest, request: Request):
    _local(request)
    db_path = _db(request)
    book = str(body.book)

    def owned_book_exists():   # G13: SQLite authorization reads stay off the event-loop thread
        auth.require_book_write(db_path, book, request.cookies.get(auth.COOKIE_NAME))
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
            return reader.execute("SELECT 1 FROM paper_portfolios WHERE id=?", (book,)).fetchone() is not None

    try:
        exists = await asyncio.to_thread(owned_book_exists)
    except auth.AuthError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from error
    if not exists:
        raise HTTPException(status_code=404, detail="Paper portfolio not found.")
    try:
        return await strategy_selection.preview(
            db_path, list(dict.fromkeys(body.symbols)), book=book,
            horizon=body.horizon, interval=body.interval, use_ai=body.ai,
            horizon_mode=body.horizon_mode, allow_overnight=body.allow_overnight,
            focus_map=body.focus, automation_mode=body.automation_mode,
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.get("/paper/automation/{run_id}/selection")
def read_selection(run_id: UUID, request: Request):
    _run_write(request, run_id)
    db_path = _db(request)
    run, symbols = _auto_run(db_path, str(run_id))
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
        reader.row_factory = sqlite3.Row
        context = strategy_selection.run_context(reader, str(run_id))
    items = [strategy_selection.public(strategy_selection.current(db_path, str(run_id), symbol), context)
             for symbol in symbols]
    return {"run": str(run_id), "enabled": bool(run["enabled"]), "items": items,
            "history": [strategy_selection.public(row) for row in strategy_selection.history(db_path, str(run_id))],
            "calls_per_hour": strategy_selection.calls_per_hour(len(symbols))}


@router.post("/paper/automation/{run_id}/selection/recheck", status_code=202)
def recheck_selection(run_id: UUID, request: Request, body: RecheckRequest | None = None):
    _run_write(request, run_id)
    run, symbols = _auto_run(_db(request), str(run_id))
    if not run["enabled"]:
        raise HTTPException(status_code=409, detail="The run is stopped.")
    if "paused_at" in run.keys() and run["paused_at"]:
        raise HTTPException(status_code=409, detail="The run is paused. Resume it to re-check strategies.")
    symbol = body.symbol if body else None
    if symbol and symbol not in symbols:
        raise HTTPException(status_code=422, detail=f"{symbol} is not part of this run.")
    strategy_selection.SUPERVISOR.request(str(run_id), symbol)
    return {"queued": True, "symbols": [symbol] if symbol else symbols}


@router.post("/paper/automation/{run_id}/selection/confirm")
def confirm_selection(run_id: UUID, body: ConfirmRequest, request: Request):
    _run_write(request, run_id)
    db_path = _db(request)
    _, symbols = _auto_run(db_path, str(run_id))
    if body.symbol not in symbols:
        raise HTTPException(status_code=422, detail=f"{body.symbol} is not part of this run.")
    try:
        state = strategy_selection.confirm(db_path, str(run_id), body.symbol, body.strategy,
                                           reviewed_key=body.proposal_key)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return strategy_selection.public(state)
