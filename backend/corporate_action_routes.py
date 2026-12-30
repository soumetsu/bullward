"""PAPER-only HTTP routes for distributions and splits (Prompt 101): coverage, stored rows and the CSV import.

Every route checks local dashboard access, refuses LIVE requests and needs the named profile's session, reads
included. No route starts a download or takes an address to fetch, and none can change the providers, their request
allowance or their order of precedence.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from . import auth, corporate_actions

router = APIRouter(prefix="/api/corporate-actions", tags=["corporate-actions"])

Symbol = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9./-]{0,15}$")]


class CsvImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_id: UUID
    csv: Annotated[str, Field(min_length=1, max_length=1_000_000)]
    origin: Annotated[str, Field(min_length=3, max_length=300)]
    coverage_start: date | None = None
    coverage_end: date | None = None
    coverage_kinds: Annotated[list[Literal["distribution", "split"]], Field(max_length=2)] = []
    coverage_symbols: Annotated[list[Symbol], Field(max_length=500)] = []
    dry_run: bool = True


def _guard(request: Request, response: Response, profile_id: UUID):
    """The database path, once this request may use the profile's data."""
    from .main import require_local_dashboard
    require_local_dashboard(request)
    named = request.headers.get("x-bullward-environment", "")
    if "live" in (part.strip().lower() for part in named.split(",")):
        raise HTTPException(403, "Corporate actions belong to PAPER.")
    response.headers["Cache-Control"] = "no-store"
    db_path = request.app.state.feed.db_path
    if not corporate_actions.profile_exists(db_path, str(profile_id)):
        raise HTTPException(404, "Profile not found.")
    try:
        auth.require_profile_write(db_path, str(profile_id), request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error
    return db_path


@router.get("/coverage")
def read_coverage(profile_id: UUID, request: Request, response: Response,
                  symbols: Annotated[str, Query(max_length=1000)] = "SPY",
                  interval: Literal["1d", "1m", "5m", "15m", "30m", "1h"] = "1d",
                  start: date = date(2017, 1, 1), end: date | None = None):
    db_path = _guard(request, response, profile_id)
    names = [part.strip() for part in symbols.split(",") if part.strip()]
    if not 1 <= len(names) <= 50:
        raise HTTPException(422, "Name 1 to 50 symbols.")
    last = end or date.fromisoformat(corporate_actions.last_answerable_day(datetime.now(UTC)))
    if start > last:
        raise HTTPException(422, "The first date must not be after the last date.")
    return {"start": start.isoformat(), "end": last.isoformat(), **corporate_actions.coverage_report(
        db_path, str(profile_id), names, start.isoformat(), last.isoformat(), interval=interval)}


@router.get("/events")
def read_events(profile_id: UUID, symbol: Annotated[str, Query(pattern=r"^[A-Za-z][A-Za-z0-9./-]{0,15}$")],
                request: Request, response: Response, history: bool = False,
                limit: Annotated[int, Query(ge=1, le=2000)] = 500):
    db_path = _guard(request, response, profile_id)
    return {"events": corporate_actions.list_events(db_path, symbol, profile_id=str(profile_id),
                                                    history=history, limit=limit)}


@router.post("/import")
def import_file(body: CsvImport, request: Request, response: Response):
    """Checks only, unless ``dry_run`` is false."""
    db_path = _guard(request, response, body.profile_id)
    try:
        return corporate_actions.import_csv(
            db_path, str(body.profile_id), body.csv, origin=body.origin, coverage_kinds=body.coverage_kinds,
            coverage_symbols=body.coverage_symbols, dry_run=body.dry_run,
            coverage_start=body.coverage_start and body.coverage_start.isoformat(),
            coverage_end=body.coverage_end and body.coverage_end.isoformat())
    except corporate_actions.ImportProblem as error:
        raise HTTPException(422, {"message": "The file was not imported.", "problems": error.problems}) from error


@router.delete("/import/{batch_id}")
def withdraw(batch_id: Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")], profile_id: UUID, request: Request, response: Response):
    found = corporate_actions.withdraw_import(_guard(request, response, profile_id), str(profile_id), batch_id)
    if found is None:
        raise HTTPException(404, "Import not found.")
    return found
