"""PAPER-only HTTP routes for the Causal Historical Automation Testing Lab (Prompt 98).

Every route checks local dashboard access, refuses LIVE requests (X-Bullward-Environment: live -> 403),
and enforces profile/experiment ownership via ``backend/auth.py``.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextlib import asynccontextmanager
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from . import auth, sim_lab


@asynccontextmanager
async def _lab_lifespan(app):
    # The containing app has already migrated the database and built the feed.
    try:
        await asyncio.to_thread(sim_lab.recover_orphans, app.state.feed.db_path)
    except sqlite3.OperationalError:
        logging.getLogger(__name__).exception("Could not reconcile interrupted Lab jobs at startup")
    yield


router = APIRouter(prefix="/api/sim-lab", tags=["sim-lab"], lifespan=_lab_lifespan)


class ExperimentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_id: UUID
    name: Annotated[str, Field(min_length=1, max_length=120)]
    engine: Literal["legacy_intraday", "multi_sleeve", "single_strategy", "auto_select", "options_sim"] = "legacy_intraday"
    granularity: Literal["single_day", "multi_day", "walk_forward", "continuous"] = "single_day"
    interval: Literal["1m", "5m", "15m", "30m", "1h", "1d"] = "15m"
    symbols: Annotated[list[str], Field(min_length=1, max_length=sim_lab.MAX_SYMBOLS_PER_EXPERIMENT)]
    start_date: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
    end_date: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
    window_days: Annotated[int, Field(ge=1, le=260)] = 5
    max_runs: Annotated[int, Field(ge=1, le=sim_lab.MAX_RUNS_PER_EXPERIMENT)] = 20
    starting_equity: Annotated[float, Field(ge=100.0, le=100_000_000.0, allow_inf_nan=False)] = 25_000.0
    ai_mode: Literal["none", "ai", "paired_ab"] = "none"
    blind_dates: bool = True
    ai_budget_usd: Annotated[float, Field(ge=0.0, le=25.0, allow_inf_nan=False)] = 1.0
    workers: Annotated[int, Field(ge=1, le=16)] = sim_lab.DEFAULT_WORKERS
    config: dict = Field(default_factory=dict)
    compare_config: dict | None = None


def _db(request: Request):
    return request.app.state.feed.db_path


def _local_paper(request: Request, response: Response):
    from .main import require_local_dashboard
    require_local_dashboard(request)
    named = request.headers.get("x-bullward-environment", "")
    if "live" in (part.strip().lower() for part in named.split(",")):
        raise HTTPException(403, "Automation Lab runs in PAPER mode only.")
    response.headers["Cache-Control"] = "no-store"


def _guard_profile(request: Request, profile_id: str):
    try:
        auth.require_profile_write(_db(request), profile_id, request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error


def _guard_experiment(request: Request, experiment_id: str):
    try:
        auth.require_sim_experiment_write(_db(request), experiment_id, request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error


@router.get("/coverage")
def read_coverage(request: Request, response: Response):
    _local_paper(request, response)
    return sim_lab.coverage(_db(request))


# Finished frozen trials open from the SPY comparison. A batch adds 35 of them, which would push the
# profile's own experiments past the limit.
_OWN_EXPERIMENTS = """
    SELECT * FROM sim_experiments e WHERE profile_id = ? AND NOT EXISTS (
        SELECT 1 FROM sim_runs r JOIN spy_trials t ON t.run_id = r.id WHERE r.experiment_id = e.id)
    ORDER BY created_at DESC LIMIT ?
"""


@router.get("/experiments")
def list_experiments(profile_id: UUID, request: Request, response: Response, limit: Annotated[int, Query(ge=1, le=100)] = 40):
    _local_paper(request, response)
    _guard_profile(request, str(profile_id))
    with sim_lab._reader(_db(request)) as conn:
        rows = conn.execute(_OWN_EXPERIMENTS, (str(profile_id), limit)).fetchall()
        return {"experiments": [sim_lab._experiment_item(conn, row, detail=False) for row in rows]}


@router.post("/experiments", status_code=201)
def create_experiment(body: ExperimentCreate, request: Request, response: Response):
    _local_paper(request, response)
    _guard_profile(request, str(body.profile_id))
    try:
        return sim_lab.start_experiment(_db(request), profile_id=str(body.profile_id), **body.model_dump(exclude={"profile_id"}))
    except sim_lab.SimLabError as error:
        raise HTTPException(422, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@router.get("/experiments/{experiment_id}")
def read_experiment(experiment_id: Annotated[str, Path(min_length=4, max_length=64)], request: Request, response: Response):
    _local_paper(request, response)
    _guard_experiment(request, experiment_id)
    found = sim_lab.get_experiment(_db(request), experiment_id)
    if found is None:
        raise HTTPException(404, "Simulation experiment not found.")
    return found


@router.post("/experiments/{experiment_id}/cancel")
def cancel(experiment_id: Annotated[str, Path(min_length=4, max_length=64)], request: Request, response: Response):
    _local_paper(request, response)
    _guard_experiment(request, experiment_id)
    found = sim_lab.get_experiment(_db(request), experiment_id)
    if found is None:
        raise HTTPException(404, "Simulation experiment not found.")
    return sim_lab.cancel_experiment(_db(request), experiment_id)


@router.delete("/experiments/{experiment_id}")
def remove(experiment_id: Annotated[str, Path(min_length=4, max_length=64)], request: Request, response: Response):
    _local_paper(request, response)
    _guard_experiment(request, experiment_id)
    if not sim_lab.delete_experiment(_db(request), experiment_id):
        raise HTTPException(404, "Simulation experiment not found.")
    return {"deleted": True, "id": experiment_id}


@router.get("/runs/{run_id}")
def read_run(
    run_id: Annotated[str, Path(min_length=4, max_length=64)],
    request: Request,
    response: Response,
    limit: Annotated[int, Query(ge=1, le=2000)] = 500,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    _local_paper(request, response)
    exp_id = sim_lab.get_run_experiment_id(_db(request), run_id)
    if exp_id is None:
        raise HTTPException(404, "Simulation run not found.")
    _guard_experiment(request, exp_id)
    found = sim_lab.get_run_detail(_db(request), run_id, limit=limit, offset=offset)
    if found is None:
        raise HTTPException(404, "Simulation run not found.")
    return found
