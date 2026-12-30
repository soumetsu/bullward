"""Read routes of the paper automation performance journal (Prompt 96). Nothing here writes or reaches an order.

    GET /api/performance/runs?profile=<id>[&before=][&ids=][&active=true]    non-replay paper automation runs of the profile,
                                                               newest first, a page at a time (or the runs named
                                                               in ``ids``, comma separated, at most 50)
    GET /api/performance/runs/{run_id}[?session=][&before=]    report card, daily record, a page of trades,
                                                               breakdowns, skipped entries, problems and backtest
                                                               drift of one run (404 for a replay run or a session
                                                               the run has no record of)
    GET /api/performance/runs/{run_id}/replay/{position}?interval=   saved candles around one share trade, bounded

Guards: the loopback dashboard check plus the account guards (profile write for the list, run write for a run), the
same as the standing history route. The after-close digest is a local file only (see performance.py): it covers every
profile's runs, so no route serves it."""
from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Query, Request

from . import auth, performance

router = APIRouter(prefix="/api/performance")


def _db(request: Request):
    return request.app.state.feed.db_path


def _guard(request: Request, check, key):
    from .main import require_local_dashboard
    require_local_dashboard(request)
    try:
        check(_db(request), key, request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from error


def _known_profile(request: Request, profile: str):
    """``require_profile_write`` lets an unknown id without a password pass, so an unknown profile is refused here."""
    from . import paper_automation as pa
    with pa._reader(_db(request)) as c:
        if not c.execute("SELECT 1 FROM workstation_profiles WHERE id=?", (profile,)).fetchone():
            raise HTTPException(status_code=404, detail="Profile not found.")


Cursor = Annotated[str | None, Query(max_length=120)]


@router.get("/runs")
def list_runs(profile: UUID, request: Request, before: Cursor = None,
              ids: Annotated[str | None, Query(max_length=50 * 37)] = None, active: bool = False):
    key = str(profile)
    _guard(request, auth.require_profile_write, key)
    _known_profile(request, key)
    try:
        wanted = None if ids is None else [str(UUID(item)) for item in ids.split(",") if item]
        return performance.run_list(_db(request), key, before, ids=wanted, active=active)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.get("/runs/{run_id}")
def read_run(run_id: UUID, request: Request, session: Annotated[date | None, Query()] = None, before: Cursor = None):
    _guard(request, auth.require_run_write, str(run_id))
    try:
        return performance.run_detail(_db(request), str(run_id), session.isoformat() if session else None,
                                      before=before)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.get("/runs/{run_id}/replay/{position_id}")
def replay(run_id: UUID, position_id: Annotated[str, Path(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")],
           request: Request, interval: Literal["1m", "5m", "15m", "1h", "1d"] = "5m"):
    _guard(request, auth.require_run_write, str(run_id))
    try:
        return performance.replay_bars(_db(request), str(run_id), position_id, interval)
    except LookupError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
