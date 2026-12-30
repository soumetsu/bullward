"""HTTP routes of the shadow arena (Prompt 93C).

GET  /api/arena/experiments                       the newest experiments with their runs
GET  /api/arena/experiments/{experiment_id}       one experiment with the latest point of every run
GET  /api/arena/report?experiment_id=             the Champion/Challenger report; default the running or newest experiment
GET  /api/arena/status?profile_id=                status and coverage for the latest Active comparison
POST /api/arena/comparison                        launch or resume the frozen control and A/B/C books
POST /api/arena/experiments                       start an experiment in virtual books
POST /api/arena/experiments/{experiment_id}/stop  end an experiment

All access needs the local PAPER dashboard and the profile guard (``auth.require_profile_write``). No route here
steps an experiment, calls a model, places an order, or changes an automation, a prompt or a rule. Promotion is a report.
"""

from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from . import arena_runner, auth, shadow_arena, universe

router = APIRouter(prefix="/api/arena", tags=["arena"])


class ChallengerSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal[tuple(shadow_arena.PRESETS)] = "custom"
    label: Annotated[str, Field(min_length=1, max_length=60)] | None = None
    config: dict = Field(default_factory=dict)


class NewExperiment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, Field(min_length=1, max_length=120)]
    champion_config: dict = Field(default_factory=dict)
    challengers: Annotated[list[ChallengerSpec], Field(min_length=1, max_length=shadow_arena.MAX_CHALLENGERS)]
    initial_cash: Annotated[float, Field(ge=1, le=1_000_000_000, allow_inf_nan=False)] = 100_000.0
    note: Annotated[str, Field(max_length=1000)] | None = None
    profile_id: UUID | None = None


class StopRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_id: UUID | None = None


class ComparisonRequest(StopRequest):
    initial_cash: Annotated[float, Field(ge=100, le=100_000_000, allow_inf_nan=False)] = 25_000.


def _db(request: Request):
    return request.app.state.feed.db_path


def _local(request: Request, response: Response):
    from .main import require_local_dashboard
    require_local_dashboard(request)
    if any(part.strip().lower() not in ("", "paper") for value in request.headers.getlist("x-bullward-environment")
           for part in value.split(",")):
        raise HTTPException(403, "Shadow Arena runs in PAPER mode only.")
    response.headers["Cache-Control"] = "no-store"


def _profile_write(request: Request, profile_id: UUID | None):
    """The named profile, or without one the signed-in account, must be allowed to write. An unknown profile is refused
    here, because ``require_profile_write`` lets every id without a password pass."""
    db, token = _db(request), request.cookies.get(auth.COOKIE_NAME)
    try:
        if profile_id is None:
            account = auth.account_for_token(db, token)
            if account is None:
                raise auth.AuthError(401, "Sign in or name the profile to change the shadow arena.")
            profile_id = account["id"]
        with shadow_arena._reader(db) as connection:
            if not connection.execute("SELECT 1 FROM workstation_profiles WHERE id=?", (str(profile_id),)).fetchone():
                raise auth.AuthError(404, "Account not found.")
        auth.require_profile_write(db, str(profile_id), token)
        return str(profile_id)
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error


def _owned(request, experiment_id, profile_id):
    owner = _profile_write(request, profile_id)
    with shadow_arena._reader(_db(request)) as connection:
        if not connection.execute("SELECT 1 FROM arena_experiments WHERE id=? AND profile_id=?",
                                  (experiment_id, owner)).fetchone():
            raise HTTPException(404, "Arena experiment not found.")


def _call(function, *args, invalid=422, **kwargs):
    try:
        return function(*args, **kwargs)
    except shadow_arena.NotFound as error:
        raise HTTPException(404, str(error)) from error
    except shadow_arena.ArenaError as error:
        raise HTTPException(invalid, str(error)) from error


@router.get("/experiments")
def experiments(request: Request, response: Response, status: Literal["running", "stopped"] | None = None,
                limit: Annotated[int, Field(ge=1, le=200)] = 50, profile_id: UUID | None = None):
    _local(request, response)
    owner = _profile_write(request, profile_id)
    return {"experiments": shadow_arena.list_experiments(_db(request), status=status, limit=limit, profile_id=owner)}


@router.get("/experiments/{experiment_id}")
def experiment(experiment_id: str, request: Request, response: Response, profile_id: UUID | None = None):
    _local(request, response)
    _owned(request, experiment_id, profile_id)
    found = shadow_arena.get_experiment(_db(request), experiment_id)
    if found is None:
        raise HTTPException(404, "Arena experiment not found.")
    return found


@router.get("/report")
def report(request: Request, response: Response, experiment_id: str | None = None, profile_id: UUID | None = None):
    _local(request, response)
    if experiment_id is None:
        if profile_id is None and not request.cookies.get(auth.COOKIE_NAME):
            raise HTTPException(404, "There is no arena experiment for this session.")
        owner = _profile_write(request, profile_id)
        latest = shadow_arena.list_experiments(_db(request), status=shadow_arena.RUNNING, limit=1, profile_id=owner) \
            or shadow_arena.list_experiments(_db(request), limit=1, profile_id=owner)
        if not latest:
            raise HTTPException(404, "There is no arena experiment yet.")
        experiment_id = latest[0]["id"]
    else:
        _owned(request, experiment_id, profile_id)
    return _call(shadow_arena.build_arena_report, _db(request), experiment_id)


@router.post("/experiments", status_code=201)
def create(body: NewExperiment, request: Request, response: Response):
    _local(request, response)
    owner = _profile_write(request, body.profile_id)
    return _call(shadow_arena.create_experiment, _db(request), name=body.name, champion_config=body.champion_config,
                 challengers=[item.model_dump(exclude_none=True) for item in body.challengers],
                 initial_cash=body.initial_cash, note=body.note, profile_id=owner)


@router.post("/experiments/{experiment_id}/stop")
def stop(experiment_id: str, request: Request, response: Response, body: StopRequest | None = None):
    _local(request, response)
    _owned(request, experiment_id, body.profile_id if body else None)
    return _call(shadow_arena.stop_experiment, _db(request), experiment_id, invalid=409)


@router.post("/comparison")
def comparison(body: ComparisonRequest, request: Request, response: Response):
    _local(request, response)
    owner = _profile_write(request, body.profile_id)
    if body.initial_cash == 25_000:
        from . import spy_research
        return {"experiment_id": _call(spy_research.launch_forward, _db(request), owner, invalid=409)}
    return {"experiment_id": _call(arena_runner.start_comparison, _db(request), owner, universe.CURATED_SYMBOLS,
                                   body.initial_cash, invalid=409)}


@router.get("/status")
def status(request: Request, response: Response, profile_id: UUID | None = None):
    _local(request, response)
    return arena_runner.status(_db(request), _profile_write(request, profile_id))
