"""HTTP routes for pausing and resuming live paper automation runs (Prompt 79 E2).

POST /api/paper/automation/{run_id}/pause         pause a running live run (no entries, claims or model calls;
                                                    pending automated entries cancelled; exits keep running)
GET  /api/paper/automation/{run_id}/feasibility   deterministic resume check of a paused run (read-only)
POST /api/paper/automation/{run_id}/resume        resume after the owner reviewed the check

Writes are guarded like Stop: the local dashboard origin plus run ownership (auth.require_run_write).
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from . import auth, run_pause

router = APIRouter(prefix="/api/paper/automation")


class ResumeRequest(BaseModel):
    # The outcome the owner reviewed; a worse current outcome is refused so the owner reviews it again.
    expected: Literal["feasible", "feasible_with_changes"] | None = None


class StartFreshRequest(BaseModel):
    webull_paper: bool


def _db(request: Request):
    return request.app.state.feed.db_path


def _run_write(request: Request, run_id):
    from .main import require_local_dashboard
    require_local_dashboard(request)
    try:
        auth.require_run_write(_db(request), str(run_id), request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from error


def _call(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except ValueError as error:
        status = 404 if "not found" in str(error) else 409
        raise HTTPException(status_code=status, detail=str(error)) from error


@router.post("/{run_id}/pause")
def pause_run(run_id: UUID, request: Request):
    _run_write(request, run_id)
    return _call(run_pause.pause, _db(request), str(run_id))


@router.get("/{run_id}/feasibility")
def read_feasibility(run_id: UUID, request: Request):
    _run_write(request, run_id)
    return _call(run_pause.feasibility, _db(request), str(run_id))


@router.post("/{run_id}/resume")
def resume_run(run_id: UUID, request: Request, body: ResumeRequest | None = None):
    _run_write(request, run_id)
    if body is None or body.expected is None:
        raise HTTPException(status_code=422, detail="Review the feasibility check before resuming.")
    return _call(run_pause.resume, _db(request), str(run_id), expected=body.expected)


@router.post("/{run_id}/start-fresh", status_code=201)
def start_fresh_run(run_id: UUID, request: Request, body: StartFreshRequest):
    _run_write(request, run_id)
    return _call(run_pause.start_fresh, _db(request), str(run_id), webull_paper=body.webull_paper)
