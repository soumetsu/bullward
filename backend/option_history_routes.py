"""PAPER-only routes for recorded option quotes, imports and replays (Prompt 101).

Every route needs the local dashboard, refuses LIVE requests, and checks the profile's own sign-in, reads included. A
dataset, Lab run or replay of another profile gets the same 404 as one that does not exist. No route here asks a
provider for data or touches an order: the recorder runs in the lifespan, and replays only read what it stored."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from . import auth, option_history, option_replay

router = APIRouter(prefix="/api/option-history", tags=["option-history"])
Identifier = Annotated[str, Path(pattern=r"^[a-z_0-9]{4,64}$")]
DatasetQuery = Annotated[str, Query(pattern=r"^[a-z_0-9]{4,64}$")]


class ImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_id: UUID
    name: Annotated[str, Field(min_length=1, max_length=80)]
    vendor: Annotated[str, Field(min_length=1, max_length=80)]
    license_ref: Annotated[str, Field(min_length=3, max_length=200)]
    license_confirmed: Literal[True]
    dataset_id: Annotated[str, Field(pattern=r"^oh_[0-9a-f]{32}$")] | None = None
    data: Annotated[str, Field(min_length=1)]       # import_csv limits the size, without echoing the file in an error


def _db(request: Request):
    return request.app.state.feed.db_path


def _paper(request: Request, response: Response):
    from .main import require_local_dashboard
    require_local_dashboard(request)
    named = request.headers.get("x-bullward-environment", "")
    if "live" in (part.strip().lower() for part in named.split(",")):
        raise HTTPException(403, "Option history and replays run in PAPER mode only.")
    response.headers["Cache-Control"] = "no-store"


def _owned(request: Request, profile_id) -> str:
    try:
        auth.require_profile_write(_db(request), str(profile_id), request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error
    if not option_history.profile_exists(_db(request), str(profile_id)):
        raise HTTPException(404, "Profile not found.")
    return str(profile_id)


def _profile(profile_id: UUID, request: Request, _: Annotated[None, Depends(_paper)]) -> str:
    return _owned(request, profile_id)


Profile = Annotated[str, Depends(_profile)]
Paper = Annotated[None, Depends(_paper)]


def _answer(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except option_history.OptionHistoryError as error:
        detail = {"message": str(error), "rows": error.rows} if error.rows else str(error)
        raise HTTPException(error.status, detail) from error


@router.get("/status")
def read_status(profile: Profile, request: Request):
    return option_history.status(_db(request))


@router.get("/coverage")
def read_coverage(profile: Profile, request: Request, dataset_id: DatasetQuery = option_history.SCHWAB,
                  start_date: date | None = None, end_date: date | None = None):
    if start_date and end_date and start_date > end_date:
        raise HTTPException(422, "start_date must be on or before end_date.")
    return _answer(option_history.coverage, _db(request), dataset_id, profile, start_date, end_date)


@router.get("/datasets")
def read_datasets(profile: Profile, request: Request):
    return {"datasets": option_history.datasets(_db(request), profile),
            "columns": {"required": option_history.REQUIRED, "optional": option_history.OPTIONAL}}


@router.post("/imports", status_code=201)
def import_quotes(body: ImportRequest, request: Request, _: Paper):
    profile = _owned(request, body.profile_id)
    return _answer(option_history.import_csv, _db(request), profile, body.data, name=body.name.strip(), vendor=body.vendor.strip(),
                   license_ref=body.license_ref.strip(), license_confirmed=body.license_confirmed, dataset_id=body.dataset_id)


@router.delete("/datasets/{dataset_id}")
def remove_dataset(dataset_id: Identifier, profile: Profile, request: Request):
    if not option_history.delete_dataset(_db(request), dataset_id, profile):
        raise HTTPException(404, "Option dataset not found.")
    return {"deleted": True}


@router.get("/lab-runs")
def read_lab_runs(profile: Profile, request: Request):
    return {"runs": option_replay.lab_runs(_db(request), profile)}


@router.get("/replays")
def read_replays(profile: Profile, request: Request):
    return {"replays": option_replay.list_replays(_db(request), profile)}


@router.post("/replays", status_code=202)
def create_replay(body: option_replay.ReplayRequest, request: Request, _: Paper):
    _owned(request, body.profile_id)
    return _answer(option_replay.start_replay, _db(request), body)


@router.get("/replays/{replay_id}")
def read_replay(replay_id: Identifier, profile: Profile, request: Request):
    return _answer(option_replay.get_replay, _db(request), replay_id, profile)


@router.delete("/replays/{replay_id}")
def remove_replay(replay_id: Identifier, profile: Profile, request: Request):
    _answer(option_replay.delete_replay, _db(request), replay_id, profile)
    return {"deleted": True}
