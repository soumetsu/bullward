"""LIVE automation routes (Prompt 87 F), locked: see ``live_automation``. A signed-in session on a password-protected profile and the
LIVE environment header are needed. No route sends an order, and none takes anything from a paper run."""
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Query
from pydantic import Field, StringConstraints

from . import live_automation as automation
from .live_order_routes import Body, Typed
from .live_routes import Database, Fingerprint, Profile, live_session

Run = Annotated[str, Path(pattern=r"^la_[0-9a-f]{32}$")]
Lot = Annotated[str, Path(pattern=r"^ll_[0-9a-f]{32}$")]
AccountId = Annotated[str, Field(pattern=r"^lv_[0-9a-f]{32}$")]
Percent = Annotated[Decimal, Field(gt=0, le=100, decimal_places=2)]
Count = Annotated[int, Field(strict=True, ge=1, le=10)]
Symbol = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z]{1,5}$")]

router = APIRouter(prefix="/api/live/automation", dependencies=[Depends(live_session)])


class Ticker(Body):
    symbol: Symbol
    interval: Literal[automation.INTERVALS] = "15m"


class Settings(Body):
    """A limit that is left out gets its default."""
    tickers: list[Ticker] = Field(min_length=1, max_length=automation.MAX_TICKERS)
    risk_pct: Percent | None = None
    position_pct: Percent | None = None
    loss_pct: Percent | None = None
    max_entries: Count | None = None
    max_losing: Count | None = None


class Change(Settings):
    settings_hash: Fingerprint          # of the settings the form started from


class NewRun(Settings):
    account: AccountId


class Stop(Body):
    lot: Literal["keep", "hand_over"] = "keep"


class Arm(Body):
    settings_hash: Fingerprint
    typed: Typed = None


class Settle(Body):
    typed: Typed = None


@router.get("")
def read(profile: Profile, path: Database):
    return automation.status(path, profile)


@router.post("/preview")
def preview(body: NewRun, profile: Profile, path: Database):
    return automation.preview(path, profile, body.account, body.model_dump(exclude={"account"}))


@router.post("/runs", status_code=201)
def create(body: NewRun, profile: Profile, path: Database):
    return automation.create(path, profile, body.account, body.model_dump(exclude={"account"}))


@router.put("/runs/{run}")
def update(run: Run, body: Change, profile: Profile, path: Database):
    return automation.update(path, profile, run, body.model_dump())


@router.post("/runs/{run}/pause")
def pause(run: Run, profile: Profile, path: Database):
    return automation.pause(path, profile, run)


@router.post("/runs/{run}/resume")
def resume(run: Run, profile: Profile, path: Database):
    return automation.resume(path, profile, run)


@router.post("/runs/{run}/stop")
def stop(run: Run, profile: Profile, path: Database, body: Stop | None = None):
    return automation.stop(path, profile, run, body.lot if body else "keep")


@router.post("/runs/{run}/disarm")
def disarm(run: Run, profile: Profile, path: Database):
    return automation.disarm(path, profile, run)


@router.post("/off")
def off(profile: Profile, path: Database):
    return automation.off(path, profile)


@router.post("/runs/{run}/arm")
def arm(run: Run, body: Arm, profile: Profile, path: Database):
    return automation.arm(path, profile, run, body.settings_hash, body.typed)


@router.post("/lots/{lot}/settle")
def settle(lot: Lot, body: Settle, profile: Profile, path: Database):
    return automation.settle(path, profile, lot, body.typed)


@router.get("/runs/{run}/jobs")
def jobs(run: Run, profile: Profile, path: Database, cursor: Annotated[int | None, Query(ge=1)] = None):
    return automation.jobs(path, profile, run, cursor)
