from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, Request, HTTPException, Query
from pydantic import BaseModel, Field

from . import option_chain, venues, webull

router=APIRouter(prefix="/api")


def checked(fn,*args):
    try:
        return fn(*args)
    except webull.WebullError as e:
        raise HTTPException(503,f"Webull request failed ({e.status}). Check permissions or retry.") from None
    except ValueError as e:
        raise HTTPException(400,str(e)) from None
    except Exception:
        raise HTTPException(503,"Paper data unavailable. Check order history before retrying.") from None


@router.post("/profiles/{profile}/webull-paper")
def link(profile:UUID,request:Request):
    from .main import require_local_dashboard
    require_local_dashboard(request)
    return {"id":checked(venues.link,request.app.state.feed.db_path,str(profile))}


@router.get("/options")
def chain(request:Request,symbol:str=Query(pattern=r"^[A-Z][A-Z0-9.]{0,5}$"),expiry:date|None=None,
          count:int=Query(10,ge=1,le=40),center:float|None=Query(None,gt=0,lt=100000)):
    return checked(option_chain.chain,request.app.state.feed.db_path,symbol,expiry.isoformat() if expiry else None,count,center)


class Ticket(BaseModel):
    book: UUID | Literal["live"]
    code: str=Field(pattern=r"^[A-Z][A-Z0-9.\-]{0,23}$")
    option: bool
    side: Literal["BUY","SELL"]
    quantity: int=Field(strict=True,ge=1,le=10000)
    limit: Decimal=Field(gt=0,le=1000000,decimal_places=4)
    request_id: UUID


@router.post("/paper/tickets")
def order(ticket:Ticket,request:Request):
    from .main import require_local_dashboard
    require_local_dashboard(request)
    status,message=checked(venues.submit,request.app.state.feed.db_path,str(ticket.book),ticket.code,ticket.option,
                           ticket.side,ticket.quantity,ticket.limit,ticket.request_id.hex)
    return dict(status=status,message=message)


class Confirmation(BaseModel):
    confirm: Literal[True]
    orders: list[dict]


@router.get("/paper/{book}/ai-close")
def preview_close(book:str,request:Request):
    from . import liquidation
    return checked(liquidation.preview,request.app.state.feed.db_path,book)


@router.post("/paper/{book}/ai-close")
def confirm_close(book:str,body:Confirmation,request:Request):
    from .main import require_local_dashboard
    from . import liquidation
    require_local_dashboard(request)
    return checked(liquidation.close,request.app.state.feed.db_path,book,body.orders)
