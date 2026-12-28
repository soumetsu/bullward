"""LIVE order routes (Prompt 87 E-be), locked: see ``live_execution``. Every request needs a signed-in session on a
password-protected profile and the LIVE environment header. No route takes an account hash, a broker id or a host: an
order at the broker is named by its keyed ``ref``. Unknown fields are refused."""
import asyncio
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from pydantic import BaseModel, ConfigDict, Field

from . import auth, live_automation, live_execution as execution
from .live_routes import Account, Database, Fingerprint, Profile, live_session


def session_digest(request: Request):
    """Which signed-in session asks, as the sessions table knows it. ``live_session`` has checked the token itself."""
    return auth._token_digest(request.cookies.get(auth.COOKIE_NAME))


Session = Annotated[str, Depends(session_digest)]
Intent = Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")]
Ref = Annotated[str, Path(pattern=r"^[0-9a-f]{64}$")]
Price = Annotated[Decimal, Field(gt=0, le=1_000_000, decimal_places=4)]
Percent = Annotated[Decimal, Field(gt=0, le=100, decimal_places=2)]
Dollars = Annotated[Decimal, Field(gt=0, le=10_000_000, decimal_places=2)]
Typed = Annotated[str | None, Field(max_length=80)]

router = APIRouter(prefix="/api/live", dependencies=[Depends(live_session)])


def require_write(request: Request, profile: Profile, path: Database):
    try:
        auth.require_profile_write(path, profile, request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Ticket(Body):
    side: Literal["buy", "sell", "sell_short", "buy_to_cover", "sell_to_open", "buy_to_close"]
    instrument: str = Field(min_length=1, max_length=32)
    quantity: int = Field(strict=True, ge=1, le=1_000_000)
    order_type: Literal["limit", "market", "stop", "stop_limit"] = "limit"
    limit_price: Price | None = None
    stop_price: Price | None = None
    time_in_force: Literal["day", "gtc"] = "day"
    session: str = Field(default="normal", max_length=16)
    legs: list | None = None
    hand_over: Typed = None         # the words that take a position over from live automation


class Confirm(Body):
    consent: Fingerprint
    typed: Typed = None


class Modification(Body):
    quantity: int = Field(strict=True, ge=1, le=1_000_000)
    order_type: Literal["limit", "market", "stop", "stop_limit"]
    limit_price: Price | None = None
    stop_price: Price | None = None
    time_in_force: Literal["day", "gtc"] = "day"
    hand_over: Typed = None


class TypedText(Body):
    typed: Typed = None


class Resolution(Body):
    resolution: Literal["matched", "not_placed", "settled"]
    ref: Fingerprint | None = None
    filled_quantity: Decimal | None = Field(default=None, ge=0, le=1_000_000, decimal_places=4)
    typed: Typed = None


class Limits(Body):
    max_order_notional: Dollars
    max_market_notional: Dollars
    max_position_pct: Percent
    max_open_orders: int = Field(strict=True, ge=1, le=100)
    daily_loss_pct: Percent
    options_allowed: bool = False
    hand_over: Typed = None


class HandOver(Body):
    hand_over: Typed = None


class Kill(Body):
    reason: str | None = Field(default=None, max_length=200)
    mode: Literal["halt_all", "kill_new_risk"] = "halt_all"


class Liquidation(Body):
    batch: str = Field(pattern=r"^[0-9a-f]{32}$")
    typed: Typed = None


def _with_automation(status, path, profile):
    """The status with the dangers of live automation and the positions it made, for the bar that every LIVE page has."""
    return status and dict(status, automation=dict(alerts=status.get("order_alerts", []) + live_automation.dangers(path, profile),
                                                  positions=live_automation.held(path, profile)))


@router.get("/execution")
def read_status(profile: Profile, path: Database):
    return _with_automation(execution.status(path, profile), path, profile)


@router.post("/execution/kill")
async def kill(body: Kill, profile: Profile, path: Database):
    done = await execution.kill(path, profile, body.reason, body.mode)
    return dict(done, status=await asyncio.to_thread(_with_automation, done["status"], path, profile))


@router.post("/execution/rearm", dependencies=[Depends(require_write)])
def rearm(body: TypedText, profile: Profile, path: Database):
    return _with_automation(execution.rearm(path, profile, body.typed), path, profile)


@router.put("/accounts/{account}/execution/limits")
def set_limits(account: Account, body: Limits, profile: Profile, path: Database):
    if body.max_market_notional > body.max_order_notional:
        raise HTTPException(422, "The limit for market orders must not be above the limit per order.")
    return execution.set_limits(path, profile, account, body.model_dump(exclude={"hand_over"}), body.hand_over)


@router.post("/accounts/{account}/execution/activate")
async def activate(account: Account, body: TypedText, profile: Profile, path: Database):
    return await execution.activate(path, profile, account, body.typed)


@router.post("/accounts/{account}/execution/deactivate")
def deactivate(account: Account, profile: Profile, path: Database, body: HandOver | None = None):
    return execution.deactivate(path, profile, account, body and body.hand_over)


@router.post("/accounts/{account}/execution/rearm")
def rearm_account(account: Account, body: TypedText, profile: Profile, path: Database):
    return execution.rearm_account(path, profile, account, body.typed)


@router.get("/accounts/{account}/orders")
async def read_orders(account: Account, profile: Profile, path: Database):
    return await execution.orders(path, profile, account)


@router.post("/accounts/{account}/orders/prepare")
async def prepare(account: Account, body: Ticket, profile: Profile, session: Session, path: Database):
    try:
        order = execution.ticket(body.side, body.instrument, body.quantity, body.order_type, body.limit_price,
                                 body.stop_price, body.time_in_force, body.session, body.legs)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    return await execution.prepare(path, profile, session, account, order, body.hand_over)


@router.post("/accounts/{account}/orders/{ref}/modify/prepare", dependencies=[Depends(require_write)])
async def prepare_modify(account: Account, ref: Ref, body: Modification, profile: Profile, session: Session, path: Database):
    return await execution.prepare_modify(path, profile, session, account, ref, **body.model_dump())


@router.post("/orders/{intent}/confirm", dependencies=[Depends(require_write)])
async def confirm(intent: Intent, body: Confirm, profile: Profile, session: Session, path: Database):
    return await execution.confirm(path, profile, session, intent, body.consent, body.typed)


@router.post("/orders/{intent}/discard")
def discard(intent: Intent, profile: Profile, path: Database):
    return execution.discard(path, profile, intent)


@router.post("/accounts/{account}/orders/{ref}/cancel")
async def cancel(account: Account, ref: Ref, profile: Profile, path: Database):
    return await execution.cancel(path, profile, account, ref)


@router.post("/accounts/{account}/orders/cancel-entries")
async def cancel_entries(account: Account, profile: Profile, path: Database):
    return await execution.cancel_entries(path, profile, account)


@router.post("/accounts/{account}/orders/cancel-all")
async def cancel_all(account: Account, body: TypedText, profile: Profile, path: Database):
    return await execution.cancel_all(path, profile, account, body.typed)


@router.get("/accounts/{account}/reconcile")
async def reconcile(account: Account, profile: Profile, path: Database):
    return await execution.reconcile(path, profile, account)


@router.post("/orders/{intent}/resolve")
async def resolve(intent: Intent, body: Resolution, profile: Profile, path: Database):
    return await execution.resolve(path, profile, intent, body.resolution, body.ref, body.filled_quantity, body.typed)


@router.post("/accounts/{account}/liquidate/prepare")
async def prepare_liquidation(account: Account, profile: Profile, session: Session, path: Database):
    return await execution.prepare_liquidation(path, profile, session, account)


@router.post("/accounts/{account}/liquidate/confirm")
async def confirm_liquidation(account: Account, body: Liquidation, profile: Profile, session: Session, path: Database):
    return await execution.confirm_liquidation(path, profile, session, account, body.batch, body.typed)
