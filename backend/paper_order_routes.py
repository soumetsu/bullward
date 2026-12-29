"""Change and cancel the owner's own open paper orders: the local simulator and the linked Webull paper account."""
from decimal import Decimal
from functools import partial
import logging
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Request
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from . import paper, venues
from .option_routes import _book_write

router = APIRouter(prefix="/api/paper")

Book = UUID | Literal["live"]       # "live" is the built-in paper ledger. A LIVE account id fits neither
Hours = Literal["regular", "extended", "all_day"]
OrderId = Annotated[int, Path(ge=1, le=2**63 - 1)]
Ref = Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{1,64}$")]


def _order_type(value):
    """Either vocabulary: this app's "stop_limit" or Webull's "STOP_LOSS_LIMIT"."""
    return venues.FROM_ORDER_TYPE.get(value.upper(), value.lower()) if isinstance(value, str) else value


def _upper(value):
    return value.upper() if isinstance(value, str) else value


class ExpectedOrder(BaseModel):
    """A working order as the user last saw it. Sent with a change, it makes a stale view a 409 instead of a change."""
    model_config = ConfigDict(extra="forbid")
    # The full stored range, not the replacement-size cap: a change to an older, larger order must still match it.
    quantity: int = Field(ge=1, le=2**53 - 1)
    order_type: Literal["market", "limit", "stop"]
    trigger_price: Decimal | None = Field(default=None, gt=0)
    hours: Hours | None = None


class ModifyPaperOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    book: Book
    quantity: Decimal | None = Field(default=None, gt=0, le=1_000_000)
    order_type: Literal["market", "limit", "stop"] | None = None
    trigger_price: Decimal | None = Field(default=None, gt=0, le=999_999_999)
    hours: Hours | None = None
    expected: ExpectedOrder | None = None


class CancelWebullOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    book: Book
    allow_automated: bool = Field(default=False, strict=True)


class ModifyWebullOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    book: Book
    quantity: int | None = Field(default=None, strict=True, ge=1, le=1_000_000)
    order_type: Annotated[Literal["market", "limit", "stop", "stop_limit"], BeforeValidator(_order_type)] | None = None
    limit_price: Decimal | None = Field(default=None, gt=0, le=1_000_000)
    stop_price: Decimal | None = Field(default=None, gt=0, le=1_000_000)
    time_in_force: Annotated[Literal["DAY", "GTC"], BeforeValidator(_upper)] | None = None
    hours: Hours | None = None


def _write(request, change, book, *args):
    """Run one order change as the portfolio's owner. A refusal is a 409 with its reason."""
    from .main import require_local_dashboard
    require_local_dashboard(request)
    _book_write(request, book)
    try:
        return change(request.app.state.feed.db_path, str(book), *args)
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    except Exception as error:
        logging.getLogger(__name__).error("A paper order change failed (%s)", type(error).__name__)
        raise HTTPException(503, "The change could not be confirmed. Check the order before you try again.") from None


def _changes(body):
    return body.model_dump(exclude={"book"})


@router.post("/orders/{order_id}/modify")
def modify_paper_order(order_id: OrderId, body: ModifyPaperOrder, request: Request):
    return _write(request, partial(paper.modify_manual, **_changes(body)), body.book, order_id)


@router.post("/webull/orders/{ref}/cancel")
def cancel_webull_order(ref: Ref, body: CancelWebullOrder, request: Request):
    return _write(request, partial(venues.cancel_manual_order, allow_automated=body.allow_automated), body.book, ref)


@router.post("/webull/orders/{ref}/modify")
def modify_webull_order(ref: Ref, body: ModifyWebullOrder, request: Request):
    return _write(request, partial(venues.modify_manual_order, **_changes(body)), body.book, ref)
