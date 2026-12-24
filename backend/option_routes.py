import asyncio
from datetime import date
from decimal import Decimal
from functools import partial
from uuid import uuid4
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, Request, HTTPException, Query
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from . import auth, data_source, live_accounts, option_chain, schwab, schwab_login, venues, webull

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


def _book_write(request:Request,book):
    try:
        auth.require_book_write(request.app.state.feed.db_path,str(book),request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(error.status,str(error)) from error


@router.post("/profiles/{profile}/webull-paper")
def link(profile:UUID,request:Request):
    from .main import require_local_dashboard
    require_local_dashboard(request)
    try:
        auth.require_profile_write(request.app.state.feed.db_path, str(profile), request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error
    return {"id":checked(venues.link,request.app.state.feed.db_path,str(profile))}


@router.get("/options")
async def chain(request:Request,symbol:str=Query(pattern=r"^[A-Z][A-Z0-9.]{0,5}$"),expiry:date|None=None,
                count:int=Query(10,ge=1,le=40),center:float|None=Query(None,gt=0,lt=100000),
                source:Literal["auto","webull","schwab"]|None=None):
    """Schwab real-time chain by default (INVEST_DATA_SOURCE=auto); Webull when Schwab cannot serve. The
    response says which source served it (source, data_source.reason) and how old its quotes are."""
    args=(request.app.state.feed.db_path,symbol,expiry.isoformat() if expiry else None,count,center)
    choice=data_source.choose(source)
    if choice.source=="schwab" and choice.strict:
        return await schwab_checked(option_chain.chain_async(*args,source=source))
    try:
        return await option_chain.chain_async(*args,source=source)
    except webull.WebullError as e:
        raise HTTPException(503,f"Webull request failed ({e.status}). Check permissions or retry.") from None
    except ValueError as e:
        raise HTTPException(400,str(e)) from None
    except Exception:
        raise HTTPException(503,"Option data unavailable. Retry shortly.") from None


@router.get("/data-source")
def data_source_status():
    """Which market-data source serves now and why (no secrets)."""
    return data_source.get_resolver().status()


async def schwab_checked(awaitable):
    try:
        return await awaitable
    except schwab.SchwabError as e:
        ours=isinstance(e,schwab_login.Refused)      # otherwise a 401 is Schwab's, not this app's session
        raise HTTPException(e.status if ours or e.status in (400,403,404,429) else 503,
                            schwab.get_client().redact(str(e))) from None
    except ValueError as e:
        raise HTTPException(400,str(e)) from None
    except Exception:
        raise HTTPException(503,"Schwab data unavailable. Retry shortly.") from None


@router.get("/schwab/status")
def schwab_status():
    return schwab.get_client().status()


def _schwab_owner(request:Request):
    """A Schwab sign-in needs a signed-in, password-protected profile: starting one can end the current login, and the new
    login is what the linked LIVE accounts are read with. So it is also refused while another profile has Schwab connected."""
    from .main import require_local_dashboard
    require_local_dashboard(request)
    path,session=request.app.state.feed.db_path,request.cookies.get(auth.COOKIE_NAME)
    try:
        account=auth.require_live_session(path,session)
    except auth.AuthError as error:
        raise HTTPException(error.status,"Sign in with a password-protected account to connect Schwab.") from error
    live_accounts.require_free(path,account["id"],"schwab")
    return schwab_login.Caller(path,account["id"],session)


@router.get("/schwab/login")
async def open_schwab_login(request:Request):
    """Redirect to Schwab's login page; keeps the client id out of JSON responses.

    Also opens a one-shot loopback listener so the redirect is caught automatically (the browser shows a
    one-time certificate warning for 127.0.0.1). The paste endpoint remains as a fallback."""
    from . import schwab_callback
    caller=await asyncio.to_thread(_schwab_owner,request)
    try:
        client=schwab.get_client()
        url=schwab_login.begin(client,caller)
        schwab_callback.start(schwab_login.Listener(client),schwab.callback_url())
        return RedirectResponse(url,status_code=307)
    except schwab.SchwabError as e:
        raise HTTPException(503,str(e)) from None


class SchwabRedirect(BaseModel):
    redirect_url: str=Field(min_length=10,max_length=4096)


@router.post("/schwab/authorize")
async def schwab_authorize(body:SchwabRedirect,request:Request):
    caller=await asyncio.to_thread(_schwab_owner,request)
    result=await schwab_checked(schwab_login.finish(schwab.get_client(),body.redirect_url,caller))
    wake_quote_feeds(request.app)
    return result


def wake_quote_feeds(app):
    """After a Schwab login, end every feed's Webull error backoff now so it can switch back to the stream."""
    state=app.state
    feeds=[getattr(state,"feed",None),*getattr(state,"quote_feeds",{}).values(),
           *(entry[0] for entry in getattr(state,"chart_feeds",{}).values() if entry)]
    for feed in feeds:
        event=getattr(feed,"retry_quote",None)
        if event is not None:
            event.set()


OSI=r"^[A-Z][A-Z.]{0,5}\d{6}[CP]\d{8}$"
DURATION=Literal["DAY","GOOD_TILL_CANCEL","FILL_OR_KILL","IMMEDIATE_OR_CANCEL"]
SESSION=Literal["NORMAL","AM","PM","SEAMLESS"]


class SchwabPreview(BaseModel):
    """Schwab order PREVIEW. Builds the Trader API payload locally; nothing is ever sent to Schwab."""
    strategy: Literal["single","otoco","vertical"]
    symbol: str|None=Field(None,pattern=OSI)
    instruction: Literal["BUY_TO_OPEN","SELL_TO_OPEN","BUY_TO_CLOSE","SELL_TO_CLOSE"]="BUY_TO_OPEN"
    quantity: int=Field(strict=True,ge=1,le=1000)
    price: Decimal|None=Field(None,gt=0,le=100000)
    order_type: Literal["LIMIT","MARKET","NET_DEBIT","NET_CREDIT"]|None=None
    target_price: Decimal|None=Field(None,gt=0,le=100000)
    stop_price: Decimal|None=Field(None,gt=0,le=100000)
    stop_limit_price: Decimal|None=Field(None,gt=0,le=100000)
    long_symbol: str|None=Field(None,pattern=OSI)
    short_symbol: str|None=Field(None,pattern=OSI)
    opening: bool=True
    duration: DURATION="DAY"
    session: SESSION="NORMAL"


def build_preview_order(body:SchwabPreview):
    """Pure: request -> schwab.BuiltOrder. Raises ValueError for anything Schwab would reject."""
    if body.strategy=="vertical":
        if not body.long_symbol or not body.short_symbol or body.price is None:
            raise ValueError("A vertical needs long_symbol, short_symbol and a net price.")
        if body.order_type in ("MARKET",):
            raise ValueError("Verticals use NET_DEBIT, NET_CREDIT or LIMIT.")
        return schwab.build_vertical(body.long_symbol,body.short_symbol,body.quantity,body.price,
                                     order_type=body.order_type,opening=body.opening,duration=body.duration,
                                     session=body.session)
    if not body.symbol:
        raise ValueError("Choose an option contract (OSI symbol).")
    if body.strategy=="otoco":
        if body.price is None or body.target_price is None or body.stop_price is None:
            raise ValueError("A bracket needs an entry price, a target price and a stop price.")
        if body.instruction not in ("BUY_TO_OPEN","SELL_TO_OPEN"):
            raise ValueError("A bracket must open a position (BUY_TO_OPEN or SELL_TO_OPEN).")
        return schwab.build_otoco(body.symbol,body.quantity,body.price,body.target_price,body.stop_price,
                                  instruction=body.instruction,stop_limit_price=body.stop_limit_price,
                                  duration=body.duration,session=body.session)
    order_type=body.order_type or "LIMIT"
    if order_type not in ("LIMIT","MARKET"):
        raise ValueError("A single-leg order is LIMIT or MARKET.")
    return schwab.build_single_option(body.symbol,body.instruction,body.quantity,body.price,order_type=order_type,
                                      duration=body.duration,session=body.session)


@router.post("/schwab/preview-order")
def schwab_preview_order(body:SchwabPreview,request:Request):
    """Preview only: returns the Schwab payload, risk meta and a simulated acknowledgement. Never touches the
    network and never sends (this route has no send path)."""
    from .main import require_local_dashboard
    require_local_dashboard(request)
    try:
        order=build_preview_order(body)
    except ValueError as e:
        raise HTTPException(400,str(e)) from None
    preview=schwab.preview(order)
    preview["warnings"].append("Preview only: Bullward does not send Schwab orders.")
    preview["acknowledgement"]={"status":"SIMULATED","mode":"preview","sent":False,
                                "order_id":f"preview-{uuid4().hex[:12]}",
                                "reason":"Preview only. No order was sent to Schwab."}
    return preview


class Ticket(BaseModel):
    book: UUID | Literal["live"]
    code: str=Field(pattern=r"^[A-Z][A-Z0-9.\-]{0,23}$")
    option: bool
    side: Literal["BUY","SELL"]
    quantity: int=Field(strict=True,ge=1,le=10000)
    limit: Decimal=Field(gt=0,le=1000000,decimal_places=4)
    hours: Literal["regular","extended","all_day"]="regular"
    request_id: UUID


@router.post("/paper/tickets")
def order(ticket:Ticket,request:Request):
    from .main import require_local_dashboard
    require_local_dashboard(request)
    _book_write(request,ticket.book)
    status,message=checked(partial(venues.submit,hours=ticket.hours),request.app.state.feed.db_path,str(ticket.book),ticket.code,
                           ticket.option,ticket.side,ticket.quantity,ticket.limit,ticket.request_id.hex)
    return dict(status=status,message=message)


class Confirmation(BaseModel):
    confirm: Literal[True]
    orders: list[dict]


@router.get("/paper/{book}/ai-close")
def preview_close(book:UUID|Literal["live"],request:Request):
    from . import liquidation
    _book_write(request, book)
    return checked(liquidation.preview,request.app.state.feed.db_path,str(book))


@router.post("/paper/{book}/ai-close")
def confirm_close(book:UUID|Literal["live"],body:Confirmation,request:Request):
    from .main import require_local_dashboard
    from . import liquidation
    require_local_dashboard(request)
    _book_write(request,book)
    return checked(liquidation.close,request.app.state.feed.db_path,str(book),body.orders)
