"""HTTP routes of the shadow arena (Prompt 93C).

GET  /api/arena/experiments                       the newest experiments with their runs
GET  /api/arena/experiments/{experiment_id}       one experiment with the latest point of every run
GET  /api/arena/report?experiment_id=             the Champion/Challenger report; default the running or newest experiment
POST /api/arena/experiments                       start an experiment in virtual books
POST /api/arena/experiments/{experiment_id}/stop  end an experiment

Writes need the local dashboard origin and the profile's own session (``auth.require_profile_write``). No route here
steps an experiment, calls a model, places an order, or changes an automation, a prompt or a rule. Promotion is a report.
"""

from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from . import auth, shadow_arena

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


def _db(request: Request):
    return request.app.state.feed.db_path


def _local(request: Request, response: Response):
    from .main import require_local_dashboard
    require_local_dashboard(request)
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
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error


def _call(function, *args, invalid=422, **kwargs):
    try:
        return function(*args, **kwargs)
    except shadow_arena.NotFound as error:
        raise HTTPException(404, str(error)) from error
    except shadow_arena.ArenaError as error:
        raise HTTPException(invalid, str(error)) from error


@router.get("/experiments")
def experiments(request: Request, response: Response, status: Literal["running", "stopped"] | None = None,
                limit: Annotated[int, Field(ge=1, le=200)] = 50):
    _local(request, response)
    return {"experiments": shadow_arena.list_experiments(_db(request), status=status, limit=limit)}


@router.get("/experiments/{experiment_id}")
def experiment(experiment_id: str, request: Request, response: Response):
    _local(request, response)
    found = shadow_arena.get_experiment(_db(request), experiment_id)
    if found is None:
        raise HTTPException(404, "Arena experiment not found.")
    return found


@router.get("/report")
def report(request: Request, response: Response, experiment_id: str | None = None):
    _local(request, response)
    if experiment_id is None:
        latest = shadow_arena.list_experiments(_db(request), status=shadow_arena.RUNNING, limit=1) \
            or shadow_arena.list_experiments(_db(request), limit=1)
        if not latest:
            raise HTTPException(404, "There is no arena experiment yet.")
        experiment_id = latest[0]["id"]
    return _call(shadow_arena.build_arena_report, _db(request), experiment_id)


@router.post("/experiments", status_code=201)
def create(body: NewExperiment, request: Request, response: Response):
    _local(request, response)
    _profile_write(request, body.profile_id)
    return _call(shadow_arena.create_experiment, _db(request), name=body.name, champion_config=body.champion_config,
                 challengers=[item.model_dump(exclude_none=True) for item in body.challengers],
                 initial_cash=body.initial_cash, note=body.note)


@router.post("/experiments/{experiment_id}/stop")
def stop(experiment_id: str, request: Request, response: Response, body: StopRequest | None = None):
    _local(request, response)
    _profile_write(request, body.profile_id if body else None)
    return _call(shadow_arena.stop_experiment, _db(request), experiment_id, invalid=409)
