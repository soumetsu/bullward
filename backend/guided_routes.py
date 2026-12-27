"""HTTP routes of Guided Investing (Prompt 93D). PAPER only.

Every portfolio route needs the local dashboard and passes ``auth.require_book_write`` for the owning profile, reads
included (the existing pattern for protected reads). LIVE accounts and LIVE requests get 403. Prices always come from
stored trades; a request never supplies one.
"""

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Request, Response
from pydantic import BaseModel, Field

from . import auth, guided_investing as guided

router = APIRouter(prefix="/api/guided", tags=["guided"])
Book = UUID | Literal["live"]
ProposalId = Annotated[str, Path(min_length=1, max_length=64)]


class PlanEdit(BaseModel):
    model_config = {"extra": "forbid"}
    tier: Literal["conservative", "moderate", "growth", "aggressive"]
    drift_band_pct: Annotated[float, Field(ge=guided.MIN_DRIFT_BAND, le=guided.MAX_DRIFT_BAND)] = 5.0
    rebalance_cadence: Literal["quarterly", "semiannual", "annual", "drift_only"] = "quarterly"
    auto_deploy_cash: bool = True


class ProposeRequest(BaseModel):
    model_config = {"extra": "forbid"}
    cash_only: bool = False


class DistributionEntry(BaseModel):
    model_config = {"extra": "forbid"}
    symbol: Literal["VTI", "VXUS", "BND", "SGOV"]
    kind: Literal["dividend", "interest", "yield"]
    pay_date: date
    ex_date: date | None = None
    amount_per_share: Annotated[Decimal, Field(gt=0, le=guided.MAX_AMOUNT_PER_SHARE, decimal_places=6)]


def _db(request: Request):
    return request.app.state.feed.db_path


def _call(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except guided.GuidedLiveBlocked as error:
        raise HTTPException(403, str(error)) from error
    except guided.GuidedNotFound as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


def _local_paper(request: Request, response: Response):
    from .main import require_local_dashboard
    require_local_dashboard(request)
    named = request.headers.get("x-bullward-environment", "")
    if "live" in (part.strip().lower() for part in named.split(",")):
        raise HTTPException(403, "Guided Investing is for paper portfolios only.")
    response.headers["Cache-Control"] = "no-store"


def _owned(request: Request, book: str) -> str:
    """The owning profile of a paper portfolio, after the account guard. 403 for LIVE ids, 404 for unknown books."""
    if guided.is_live_account_id(book):
        raise HTTPException(403, "Guided Investing is for paper portfolios only.")
    try:
        auth.require_book_write(_db(request), book, request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error
    with guided._reader(_db(request)) as connection:
        row = connection.execute("SELECT profile_id FROM paper_portfolios WHERE id=?", (book,)).fetchone()
    if row is None:
        raise HTTPException(404, "Paper portfolio not found.")
    return row["profile_id"]


def _stored_prices(db_path):
    return {symbol: quote["price"] for symbol, quote in guided.stored_quotes(db_path).items() if quote}


@router.get("/tiers")
def read_tiers():
    return {"symbols": list(guided.GUIDED_SYMBOLS), "funds": guided.GUIDED_FUNDS,
            "tiers": [{"id": key, **value} for key, value in guided.GUIDED_TIERS.items()]}


@router.get("/plan/{book}")
def read_plan(book: Book, request: Request, response: Response):
    book_id = str(book)
    _local_paper(request, response)
    _owned(request, book_id)
    return _call(guided.plan_overview, _db(request), book_id)


@router.put("/plan/{book}")
def save_plan(book: Book, body: PlanEdit, request: Request, response: Response):
    book_id = str(book)
    _local_paper(request, response)
    owner = _owned(request, book_id)
    return _call(guided.create_or_update_plan, _db(request), book=book_id, profile_id=owner, **body.model_dump())


@router.post("/plan/{book}/pause")
def pause(book: Book, request: Request, response: Response):
    book_id = str(book)
    _local_paper(request, response)
    _owned(request, book_id)
    return _call(guided.pause_plan, _db(request), book_id)


@router.post("/plan/{book}/propose")
def propose(book: Book, request: Request, response: Response, body: ProposeRequest | None = None):
    book_id = str(book)
    _local_paper(request, response)
    _owned(request, book_id)
    db_path = _db(request)
    plan = guided.get_plan(db_path, book_id)
    if plan is None:
        raise HTTPException(404, "This portfolio has no guided plan.")
    return _call(guided.build_rebalance_proposal, db_path, plan_id=plan["id"], prices_by_symbol=_stored_prices(db_path),
                 cash_only=bool(body and body.cash_only))


@router.post("/proposals/{proposal_id}/execute")
def execute(proposal_id: ProposalId, request: Request, response: Response):
    _local_paper(request, response)
    db_path = _db(request)
    proposal = guided.get_proposal(db_path, proposal_id)
    if proposal is None:
        raise HTTPException(404, "Rebalance proposal not found.")
    _owned(request, proposal["book"])
    return _call(guided.execute_proposal, db_path, proposal_id=proposal_id, prices_by_symbol=_stored_prices(db_path))


@router.post("/distributions/{book}")
def record_distribution(book: Book, body: DistributionEntry, request: Request, response: Response):
    book_id = str(book)
    _local_paper(request, response)
    _owned(request, book_id)
    return _call(guided.record_and_credit_distribution, _db(request), book=book_id, **body.model_dump())
