from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, Request, HTTPException, Query
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import option_chain, schwab, venues, webull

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
async def chain(request:Request,symbol:str=Query(pattern=r"^[A-Z][A-Z0-9.]{0,5}$"),expiry:date|None=None,
                count:int=Query(10,ge=1,le=40),center:float|None=Query(None,gt=0,lt=100000),
                source:Literal["webull","schwab"]="webull"):
    args=(request.app.state.feed.db_path,symbol,expiry.isoformat() if expiry else None,count,center)
    if source=="schwab":
        return await schwab_checked(option_chain.schwab_chain(*args))
    return await run_in_threadpool(checked,option_chain.chain,*args)


async def schwab_checked(awaitable):
    try:
        return await awaitable
    except schwab.SchwabError as e:
        raise HTTPException(e.status if e.status in (400,403,404,429) else 503,
                            schwab.get_client().redact(str(e))) from None
    except ValueError as e:
        raise HTTPException(400,str(e)) from None
    except Exception:
        raise HTTPException(503,"Schwab data unavailable. Retry shortly.") from None


@router.get("/schwab/status")
def schwab_status():
    return schwab.get_client().status()


@router.get("/schwab/login")
async def schwab_login(request:Request):
    """Redirect to Schwab's login page; keeps the client id out of JSON responses.

    Also opens a one-shot loopback listener so the redirect is caught automatically (the browser shows a
    one-time certificate warning for 127.0.0.1). The paste endpoint remains as a fallback."""
    from .main import require_local_dashboard
    from . import schwab_callback
    require_local_dashboard(request)
    try:
        client=schwab.get_client()
        url=client.authorize_url()
        schwab_callback.start(client,schwab.callback_url())
        return RedirectResponse(url,status_code=307)
    except schwab.SchwabError as e:
        raise HTTPException(503,str(e)) from None


class SchwabRedirect(BaseModel):
    redirect_url: str=Field(min_length=10,max_length=4096)


@router.post("/schwab/authorize")
async def schwab_authorize(body:SchwabRedirect,request:Request):
    from .main import require_local_dashboard
    require_local_dashboard(request)
    return await schwab_checked(schwab.get_client().authorize(body.redirect_url))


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
