"""LIVE routes (Prompt 87 C-be): the account registry, manual accounts and brokerage connections. No order can be placed here.

Every request needs a signed-in session on a password-protected profile, and names an ``lv_`` account of that profile.
``EnvironmentGuard`` keeps the two environments apart: LIVE paths serve only requests that say ``live``, and nothing else
serves those."""
import asyncio
from contextlib import asynccontextmanager
import csv
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, Field, field_validator
from starlette.responses import JSONResponse

from . import analyzer_routes, auth, compare, holdings, live_accounts as live, live_execution, schwab_login, webull_login
from .brokers import routes as broker_routes
from .brokers.service import get_service
from .imports import Apply, Preview
from .workspace import Name

HEADER = b"x-bullward-environment"


class EnvironmentGuard:
    """409 for a request whose ``X-Bullward-Environment`` does not fit its path. Without the header a path is paper."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        path = scope["path"]
        needed = "live" if path == "/api/live" or path.startswith("/api/live/") else "paper"
        named = {part.strip().lower() for name, value in scope["headers"] if name.lower() == HEADER
                 for part in value.decode("latin-1").split(",")} or {"paper"}
        if named == {needed}:
            return await self.app(scope, receive, send)
        if scope["type"] == "websocket":
            return await send({"type": "websocket.close", "code": 1008})
        message = ("This is a LIVE address. Switch to LIVE to use it." if needed == "live"
                   else "This is a PAPER address. It does not serve LIVE requests.")
        await JSONResponse({"detail": message}, 409)(scope, receive, send)


def db_path(request: Request):
    return request.app.state.feed.db_path


def live_session(request: Request, response: Response):
    from .main import require_local_dashboard
    require_local_dashboard(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        return auth.require_live_session(db_path(request), request.cookies.get(auth.COOKIE_NAME))["id"]
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error


Profile = Annotated[str, Depends(live_session)]
Database = Annotated[object, Depends(db_path)]
Account = Annotated[str, Path(pattern=r"^lv_[0-9a-f]{32}$")]
Provider = Literal["schwab", "webull"]
Amount = Annotated[Decimal, Field(ge=0, le=live.MAX_AMOUNT, decimal_places=2)]
Fingerprint = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def live_scope(profile: Profile, path: Database) -> broker_routes.LiveScope:
    """The accounts ``brokers/routes.py`` may read for this request."""
    return live.scope(path, profile)


router = APIRouter(prefix="/api/live", dependencies=[Depends(live_session)])


class NewAccount(BaseModel):
    name: Name
    account_type: Literal["cash", "margin", "ira", "unknown"] = "unknown"
    cash: Amount | None = None


class Rename(BaseModel):
    name: Name


class Cash(BaseModel):
    amount: Amount


class HoldingEdit(BaseModel):
    quantity: Decimal = Field(gt=0, le=live.MAX_AMOUNT, decimal_places=8)
    cost_basis: Decimal | None = Field(default=None, ge=0, le=live.MAX_AMOUNT, decimal_places=8)


class NewHolding(HoldingEdit):
    instrument: str = Field(min_length=1, max_length=32)


AccountClass = Literal["taxable", "retirement"]


class HandOver(BaseModel):
    hand_over: str | None = Field(default=None, max_length=80)          # the words that take positions over from live automation

    def leaving(self, cause="The account became read-only."):
        """(what the registry calls before an account can no longer trade, what the answer then has to say)"""
        handed = {}

        def leave(db, accounts):
            handed.update(live_execution.release_accounts(db, accounts, self.hand_over, cause))
        return leave, handed


class ClassChange(HandOver):
    account_class: AccountClass


class ClaimedAccount(BaseModel):
    fingerprint: Fingerprint
    account_class: AccountClass = "retirement"      # read-only unless the owner says taxable


class Claim(HandOver):
    accounts: list[ClaimedAccount] = Field(min_length=1, max_length=50)

    @field_validator("accounts")
    @classmethod
    def once_each(cls, value):
        if len({account.fingerprint for account in value}) != len(value):
            raise ValueError("Name each account once.")
        return value


class Release(BaseModel):
    confirm: Literal[True]


def _valid(work, *args, **options):
    try:
        return work(*args, **options)
    except (ValueError, csv.Error) as error:
        raise HTTPException(422, str(error)) from None


@router.get("/accounts")
def accounts(profile: Profile, path: Database):
    return live.accounts(path, profile)


@router.post("/accounts", status_code=201)
def create_account(body: NewAccount, profile: Profile, path: Database):
    return live.create(path, profile, body.name, body.account_type, body.cash)


@router.patch("/accounts/{account}")
def rename_account(account: Account, body: Rename, profile: Profile, path: Database):
    return live.rename(path, profile, account, body.name)


@router.post("/accounts/{account}/archive")
def archive_account(account: Account, profile: Profile, path: Database):
    return live.archive(path, profile, account)


@router.put("/accounts/{account}/cash")
def set_cash(account: Account, body: Cash, profile: Profile, path: Database):
    return live.set_cash(path, profile, account, body.amount)


@router.put("/accounts/{account}/class")
def set_class(account: Account, body: ClassChange, profile: Profile, path: Database):
    leaving, handed = body.leaving()
    return {**live.set_class(path, profile, account, body.account_class, leaving), **handed}


@router.get("/accounts/{account}/holdings")
def read_holdings(account: Account, profile: Profile, path: Database):
    return live.holdings(path, profile, account)


@router.post("/accounts/{account}/holdings", status_code=201)
def add_holding(account: Account, body: NewHolding, profile: Profile, path: Database):
    return _valid(live.put_holding, path, profile, account, body.instrument, body.quantity, body.cost_basis, new=True)


@router.put("/accounts/{account}/holdings/{instrument}")
def edit_holding(account: Account, instrument: str, body: HoldingEdit, profile: Profile, path: Database):
    return _valid(live.put_holding, path, profile, account, instrument, body.quantity, body.cost_basis, new=False)


@router.delete("/accounts/{account}/holdings/{instrument}")
def remove_holding(account: Account, instrument: str, profile: Profile, path: Database):
    return _valid(live.remove_holding, path, profile, account, instrument)


@router.get("/accounts/{account}/valuations")
def read_valuations(account: Account, profile: Profile, path: Database, days: Annotated[int, Query(ge=1, le=3660)] = 366):
    return live.valuations(path, profile, account, days)


@router.post("/accounts/{account}/import/preview")
def preview_import(account: Account, body: Preview, profile: Profile, path: Database):
    return _valid(live.preview_import, path, profile, account, body.mode, body.data)


@router.post("/accounts/{account}/import/apply")
def apply_import(account: Account, body: Apply, profile: Profile, path: Database):
    return live.apply_import(path, profile, account, body.preview_id, body.confirm)


@router.get("/compare")
async def compare_accounts(profile: Profile, path: Database,
                           account: Annotated[str, Query(pattern=r"^(all|lv_[0-9a-f]{32})$")] = "all",
                           span: Annotated[compare.Range, Query(alias="range")] = "3M",
                           benchmarks: Annotated[str, Query(max_length=40)] = compare.REFERENCE):
    """Today's holdings of one LIVE account, or of all together, against the indexes. Display only; nothing is stored."""
    try:
        return await compare.compare_live(path, account, profile, span, compare.indexes(benchmarks))
    except LookupError as error:
        raise HTTPException(404, str(error)) from error


class HoldingsCheck(BaseModel):
    account: str = Field(pattern=r"^(all|lv_[0-9a-f]{32})$")


@router.post("/analyze/holdings")
async def check_holdings(body: HoldingsCheck, profile: Profile, path: Database):
    """The Analyzer's check of what a LIVE account holds. OpenAI explains it from tickers and rounded percentages only."""
    try:
        accounts = await holdings.live(path, profile, body.account)
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    return await analyzer_routes.holdings_answer(path, holdings.as_one(accounts, "All LIVE accounts"), "live")


# ------------------------------------------------------------------------------- brokerage connections
# The broker service runs on the event loop, so these are async and keep SQLite in a thread. ``live.turns`` keeps a login's
# saved owner and the service's own connected state in step: connect, disconnect, release and a finished sign-in each change
# both in one turn. A turn is never held while a broker is being asked. So a request is started in a turn (``_ask``), is
# cancelled when the login changes (``_answer``), and is used or saved in a second turn that checks once more
# (``_unchanged``).

def _changed(provider):
    return HTTPException(409, f"The {live.PROVIDERS[provider]} connection changed in the meantime. Try again.")


def _ask(provider, read):
    """In the provider's turn: start asking the broker. Returns (the running request, the count it belongs to)."""
    task = asyncio.ensure_future(read)
    live.asking[provider].add(task)
    task.add_done_callback(live.asking[provider].discard)
    return task, live.changes[provider]


async def _answer(provider, asked):
    try:
        return await asked[0]
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():         # this request itself is being stopped
            raise
        raise _changed(provider) from None


@asynccontextmanager
async def _unchanged(provider, asked):
    """A turn, if the login is still the one that was asked."""
    async with live.turns[provider]:
        if live.changes[provider] != asked[1]:
            raise _changed(provider)
        yield


def _status(snapshot):
    return broker_routes.public(dict(provider=snapshot.provider, state=snapshot.state, message=snapshot.message,
                                     as_of=snapshot.as_of))


async def _choices(snapshot, profile, path, connected=True):
    """The login's accounts, as masks."""
    linked = (await asyncio.to_thread(live.scope, path, profile)).get(snapshot.provider, frozenset())
    return {**_status(snapshot), "connected": connected, "accounts": [
        dict(fingerprint=account.fingerprint, mask=account.mask, account_type=account.account_type,
             linked=account.fingerprint in linked) for account in snapshot.found]}


async def _discover(provider, profile, path):
    """(the login's accounts, the request for ``_unchanged``), for the profile that has it connected."""
    async with live.turns[provider]:
        await asyncio.to_thread(live.require_connected, path, profile, provider)
        asked = _ask(provider, get_service().discover(provider))
    return await _answer(provider, asked), asked


@router.post("/brokers/webull/sign-in")
async def webull_sign_in(profile: Profile, path: Database):
    """Ask Webull for access. The owner approves it in the Webull app on their phone within 5 minutes."""
    return await webull_login.start(path, profile)


@router.post("/brokers/webull/sign-in/check")
async def webull_sign_in_check(profile: Profile, path: Database):
    return await webull_login.check(path, profile)


@router.post("/brokers/{provider}/connect")
async def connect(provider: Provider, profile: Profile, path: Database):
    """Connected only once the login has listed its accounts. A failed attempt holds nothing and changes no earlier
    connection of this profile. 409 if the login changed in the meantime or a newer attempt took over."""
    async with live.turns[provider]:
        await asyncio.to_thread(live.require_connectable, path, profile, provider)
        live.login_changed(provider)
        get_service().connect(provider)
        asked = _ask(provider, get_service().discover(provider))
    snapshot = await _answer(provider, asked)
    async with _unchanged(provider, asked):
        try:
            if snapshot.found:
                await asyncio.to_thread(live.bind, path, profile, provider)
                if provider == "schwab":
                    schwab_login.cancel_others(profile)
        finally:
            owner, connected = await asyncio.to_thread(live.login, path, provider)
            if not connected:
                get_service().forget(provider)
        return await _choices(snapshot, profile, path, connected and owner == profile)


@router.post("/brokers/{provider}/discover")
async def discover(provider: Provider, profile: Profile, path: Database):
    snapshot, asked = await _discover(provider, profile, path)
    async with _unchanged(provider, asked):
        return await _choices(snapshot, profile, path)


@router.post("/brokers/{provider}/accounts", status_code=201)
async def claim(provider: Provider, body: Claim, profile: Profile, path: Database):
    snapshot, asked = await _discover(provider, profile, path)
    if not snapshot.found:
        raise HTTPException(503, snapshot.message)
    classes = {account.fingerprint: account.account_class for account in body.accounts}
    capabilities = get_service().adapters[provider].capabilities
    async with _unchanged(provider, asked):
        chosen = [(account, classes[account.fingerprint], broker_routes.public(capabilities(account.fingerprint)))
                  for account in snapshot.found if account.fingerprint in classes]
        if len(chosen) != len(classes):
            raise HTTPException(404, "The login does not share this account.")
        leaving, handed = body.leaving()
        return {"accounts": await asyncio.to_thread(live.claim, path, profile, provider, chosen, leaving), **handed}


@router.post("/brokers/{provider}/refresh")
async def refresh(provider: Provider, profile: Profile, path: Database):
    """Read the linked accounts again now and save today's total of each. The data itself is at ``/brokers/accounts``."""
    async with live.turns[provider]:
        linked = (await asyncio.to_thread(live.scope, path, profile)).get(provider)
        if not linked:
            raise HTTPException(409, f"No {live.PROVIDERS[provider]} account is linked.")
        service = get_service()
        service.refresh_order_windows(provider, linked)
        asked = _ask(provider, service.snapshot(provider, linked=linked, fresh=True))
    snapshot = await _answer(provider, asked)
    async with _unchanged(provider, asked):
        await asyncio.to_thread(live.record, path, profile, snapshot)
    return _status(snapshot)


@router.post("/brokers/{provider}/disconnect")
async def disconnect(provider: Provider, profile: Profile, path: Database, body: HandOver | None = None):
    """Archive its accounts and forget its identifiers. The login stays with this profile, and Schwab's keeps serving market
    data. A position that live automation still manages has to be taken over with typed words first."""
    async with live.turns[provider]:
        leaving, handed = (body or HandOver()).leaving("The brokerage was disconnected.")
        await asyncio.to_thread(live.unbind, path, profile, provider, leaving)
        live.login_changed(provider)
        if provider == "webull":
            webull_login.cancel(profile)
        get_service().forget(provider)
    return {**await asyncio.to_thread(live.accounts, path, profile), **handed}


@router.post("/brokers/{provider}/release")
async def release(provider: Provider, body: Release, profile: Profile, path: Database):
    """After a disconnect: this profile gives the login up. Another profile can then connect Webull and see its accounts."""
    async with live.turns[provider]:
        await asyncio.to_thread(live.release, path, profile, provider)
        live.login_changed(provider)
        if provider == "webull":
            webull_login.cancel(profile)
        get_service().forget(provider)          # a connect may have been under way
    return await asyncio.to_thread(live.accounts, path, profile)
