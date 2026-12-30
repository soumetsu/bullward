"""FastAPI routes for Multi-Asset PAPER trading, feeds, and automation (Prompt 100).

Mounted at ``/api/markets``. Every route enforces local dashboard access, rejects LIVE requests
(X-Bullward-Environment: live -> 403/409), and authorizes profile/account/run writes via ``auth.py``.
"""

from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .. import auth
from . import calendars, engine, ledger, performance_rollup
from .feeds import base as feed_base, crypto as crypto_feed, events as events_feed, fixed_income as fi_feed, forex as fx_feed, futures as fut_feed
from .strategies import catalog as strat_catalog
from .types import ASSET_CLASSES, ASSET_CLASS_META, validate_asset_class

router = APIRouter(prefix="/api/markets", tags=["markets"])

AssetClassParam = Literal["crypto", "events", "futures", "forex", "fixed_income"]


class AccountCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_id: UUID
    name: Annotated[str, Field(min_length=1, max_length=60)]
    starting_cash: Annotated[float, Field(ge=10.0, le=100_000_000.0, allow_inf_nan=False)] | None = None
    symbol: Annotated[str, Field(min_length=1, max_length=4)] | None = None
    leverage_limit: Annotated[float, Field(ge=1.0, le=50.0, allow_inf_nan=False)] | None = None


class ContributionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: Annotated[float, Field(gt=0.0, le=10_000_000.0, allow_inf_nan=False)]
    request_id: UUID


class OrderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: Annotated[str, Field(min_length=1, max_length=96)]
    side: Literal["buy", "sell", "buy_yes", "buy_no", "sell_yes", "sell_no"]
    quantity: Annotated[float, Field(gt=0.0, allow_inf_nan=False)]
    order_type: Literal["market", "limit", "stop", "stop_limit"] = "market"
    limit_price: Annotated[float, Field(gt=0.0, allow_inf_nan=False)] | None = None
    stop_price: Annotated[float, Field(gt=0.0, allow_inf_nan=False)] | None = None
    stop_loss: Annotated[float, Field(gt=0.0, allow_inf_nan=False)] | None = None
    take_profit: Annotated[float, Field(gt=0.0, allow_inf_nan=False)] | None = None
    request_id: UUID | None = None


class ClosePositionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    quantity: Annotated[float, Field(gt=0.0, allow_inf_nan=False)] | None = None


class AutomationStartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    strategy: Annotated[str, Field(min_length=1, max_length=60)]
    interval: Literal["1m", "5m", "15m", "1h", "1d"] | None = None
    risk_level: Literal["conservative", "balanced", "aggressive"] = "balanced"
    symbols: list[str] = Field(default_factory=list, max_length=30)
    config: dict = Field(default_factory=dict)


def _db(request: Request):
    return request.app.state.feed.db_path


def _local_paper(request: Request, response: Response):
    from ..main import require_local_dashboard
    require_local_dashboard(request)
    named = request.headers.get("x-bullward-environment", "")
    if "live" in (part.strip().lower() for part in named.split(",")):
        raise HTTPException(403, "Multi-asset paper markets are available in PAPER mode only.")
    response.headers["Cache-Control"] = "no-store"


def _guard_profile(request: Request, profile_id: str):
    try:
        auth.require_profile_write(_db(request), profile_id, request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error


def _guard_account(request: Request, account_id: str):
    try:
        auth.require_ma_account_write(_db(request), account_id, request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error


def _guard_run(request: Request, run_id: str):
    try:
        auth.require_ma_run_write(_db(request), run_id, request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ledger.LedgerError as error:
        raise HTTPException(422, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


# --------------------------------------------------------------------------- Overview, Health & Catalog

@router.get("/overview")
def overview(profile_id: UUID, request: Request, response: Response):
    _local_paper(request, response)
    _guard_profile(request, str(profile_id))
    return performance_rollup.profile_overview(_db(request), str(profile_id))


@router.get("/feeds/health")
def feeds_health(request: Request, response: Response):
    _local_paper(request, response)
    health_map = feed_base.all_health()
    return {
        "feeds": [{"venue": k, **v} for k, v in sorted(health_map.items())],
        "feeds_by_venue": health_map,
        "asset_classes": list(ASSET_CLASSES),
    }


@router.get("/performance")
def performance(profile_id: UUID, request: Request, response: Response,
                asset_class: AssetClassParam | None = None):
    _local_paper(request, response)
    _guard_profile(request, str(profile_id))
    return performance_rollup.performance_summary(_db(request), str(profile_id), asset_class=asset_class)


@router.get("/{asset_class}/meta")
def asset_meta(asset_class: AssetClassParam, request: Request, response: Response):
    _local_paper(request, response)
    ac = validate_asset_class(asset_class)
    if ac == "crypto":
        items = crypto_feed.catalog()
    elif ac == "futures":
        items = fut_feed.catalog()
    elif ac == "forex":
        items = fx_feed.catalog()
    elif ac == "fixed_income":
        items = fi_feed.catalog()
    else:
        items = []
    return {
        "meta": ASSET_CLASS_META[ac],
        "status": calendars.market_status(ac),
        "strategies": strat_catalog.strategies_for(ac),
        "catalog": items,
    }


@router.get("/{asset_class}/quotes")
async def asset_quotes(
    asset_class: AssetClassParam,
    request: Request,
    response: Response,
    symbols: str | None = None,
    venue: Literal["all", "kalshi", "polymarket"] = "all",
    category: str = "all",
    q: str = "",
):
    _local_paper(request, response)
    db = _db(request)
    wanted = [s.strip() for s in symbols.split(",") if s.strip()] if symbols else None
    if asset_class == "crypto":
        targets = wanted or [item["symbol"] for item in crypto_feed.CRYPTO_CATALOG]
        quotes = []
        for sym in targets[:12]:
            row = await crypto_feed.fetch_quote(sym)
            if row:
                ledger.upsert_quote(db, row)
                quotes.append(row)
        return {"quotes": quotes, "status": calendars.market_status("crypto")}
    if asset_class == "events":
        events = await events_feed.discover_events(venue=venue, category=category, query=q, limit=30)
        for ev in events:
            ledger.upsert_instrument(db, {
                "asset_class": "events", "symbol": ev["symbol"], "display_name": ev["display_name"],
                "venue": ev["venue"], "tick_size": "0.01", "qty_step": "1", "event_meta": ev,
            })
            ledger.upsert_quote(db, ev)
        return {"quotes": events, "status": calendars.market_status("events")}
    if asset_class == "futures":
        for item in fut_feed.catalog():
            ledger.upsert_instrument(db, item)
        quotes = await fut_feed.fetch_quotes(wanted, db_path=db)
        for row in quotes:
            ledger.upsert_quote(db, row)
        return {"quotes": quotes, "catalog": fut_feed.catalog(), "status": calendars.market_status("futures")}
    if asset_class == "forex":
        for item in fx_feed.catalog():
            ledger.upsert_instrument(db, item)
        quotes = await fx_feed.fetch_quotes(wanted)
        for row in quotes:
            ledger.upsert_quote(db, row)
        return {"quotes": quotes, "status": calendars.market_status("forex")}
    # fixed_income
    for item in fi_feed.catalog():
        ledger.upsert_instrument(db, item)
    quotes = await fi_feed.fetch_quotes(wanted, db_path=db)
    for row in quotes:
        ledger.upsert_quote(db, row)
    return {"quotes": quotes, "status": calendars.market_status("fixed_income")}


@router.get("/fixed_income/yield-curve")
async def yield_curve(request: Request, response: Response):
    _local_paper(request, response)
    return await fi_feed.fetch_yield_curve()


@router.get("/{asset_class}/bars")
async def asset_bars(
    asset_class: AssetClassParam,
    symbol: Annotated[str, Query(min_length=1, max_length=96)],
    request: Request,
    response: Response,
    interval: Literal["1m", "5m", "15m", "1h", "1d"] = "15m",
):
    _local_paper(request, response)
    db = _db(request)
    if asset_class == "crypto":
        bars, src = await crypto_feed.fetch_bars(symbol, interval, limit=200)
    elif asset_class == "events":
        # Resolve Polymarket yes_token strictly from trusted ma_instruments registry (never untrusted query param).
        yes_token = None
        with ledger._reader(db) as conn:
            row = conn.execute(
                "SELECT event_meta_json FROM ma_instruments WHERE asset_class='events' AND symbol=?",
                (symbol,),
            ).fetchone()
            if row and row["event_meta_json"]:
                import json
                try:
                    yes_token = json.loads(row["event_meta_json"]).get("yes_token")
                except ValueError:
                    yes_token = None
        bars, src = await events_feed.fetch_probability_history(symbol, yes_token=yes_token)
    elif asset_class == "forex":
        bars, src = await fx_feed.fetch_bars(symbol, interval, limit=160)
    else:
        # Read cached ma_bars or Schwab history_bars for bond/commodity ETFs.
        bars, src = [], "cache"
        with ledger._reader(db) as conn:
            rows = conn.execute(
                "SELECT bar_start AS timestamp, open, high, low, close, volume FROM ma_bars "
                "WHERE asset_class=? AND symbol=? AND interval=? ORDER BY bar_start DESC LIMIT 200",
                (asset_class, symbol.upper(), interval),
            ).fetchall()
            if rows:
                bars = [dict(r) for r in reversed(rows)]
            elif asset_class == "fixed_income":
                hist = conn.execute(
                    "SELECT ts_ms, open, high, low, close, volume FROM history_bars "
                    "WHERE symbol=? AND interval=? AND source='schwab' ORDER BY ts_ms DESC LIMIT 200",
                    (symbol.upper(), interval),
                ).fetchall()
                from datetime import UTC, datetime
                bars = [
                    {
                        "timestamp": datetime.fromtimestamp(r["ts_ms"] / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "open": r["open"], "high": r["high"], "low": r["low"], "close": r["close"], "volume": r["volume"],
                    }
                    for r in reversed(hist)
                ]
                src = "schwab_cache"
    if bars:
        ledger.upsert_bars(db, asset_class, symbol, interval, bars, src)
    return {"asset_class": asset_class, "symbol": symbol, "interval": interval, "source": src, "bars": bars}


# --------------------------------------------------------------------------- Accounts, Orders & Automation

@router.get("/{asset_class}/accounts")
def list_accounts(asset_class: AssetClassParam, profile_id: UUID, request: Request, response: Response):
    _local_paper(request, response)
    _guard_profile(request, str(profile_id))
    return {"accounts": ledger.list_accounts(_db(request), str(profile_id), asset_class=asset_class)}


@router.post("/{asset_class}/accounts", status_code=201)
def create_account(asset_class: AssetClassParam, body: AccountCreate, request: Request, response: Response):
    _local_paper(request, response)
    _guard_profile(request, str(body.profile_id))
    return _call(
        ledger.create_account, _db(request), profile_id=str(body.profile_id), asset_class=asset_class,
        name=body.name, starting_cash=body.starting_cash, symbol=body.symbol, leverage_limit=body.leverage_limit,
    )


@router.get("/accounts/{account_id}/state")
def read_account_state(account_id: Annotated[str, Path(pattern=r"^ma_[a-f0-9]{32}$")], request: Request, response: Response):
    _local_paper(request, response)
    _guard_account(request, account_id)
    state = _call(ledger.account_state, _db(request), account_id)
    state["run"] = engine.active_run_for_account(_db(request), account_id)
    return state


@router.post("/accounts/{account_id}/contribute")
def contribute(account_id: Annotated[str, Path(pattern=r"^ma_[a-f0-9]{32}$")], body: ContributionCreate,
               request: Request, response: Response):
    _local_paper(request, response)
    _guard_account(request, account_id)
    return _call(ledger.add_contribution, _db(request), account_id, body.amount, str(body.request_id))


@router.delete("/accounts/{account_id}")
def delete_account(account_id: Annotated[str, Path(pattern=r"^ma_[a-f0-9]{32}$")], request: Request, response: Response):
    _local_paper(request, response)
    _guard_account(request, account_id)
    if not ledger.archive_account(_db(request), account_id):
        raise HTTPException(404, "Multi-asset account not found.")
    return {"archived": True, "id": account_id}


@router.post("/accounts/{account_id}/orders", status_code=201)
def submit_order(account_id: Annotated[str, Path(pattern=r"^ma_[a-f0-9]{32}$")], body: OrderCreate,
                 request: Request, response: Response):
    _local_paper(request, response)
    _guard_account(request, account_id)
    return _call(
        ledger.place_order, _db(request), account_id=account_id, symbol=body.symbol, side=body.side,
        quantity=body.quantity, order_type=body.order_type, limit_price=body.limit_price,
        stop_price=body.stop_price, stop_loss=body.stop_loss, take_profit=body.take_profit,
        request_id=str(body.request_id) if body.request_id else None, source="manual",
    )


@router.delete("/accounts/{account_id}/orders/{order_id}")
def cancel(account_id: Annotated[str, Path(pattern=r"^ma_[a-f0-9]{32}$")], order_id: str,
           request: Request, response: Response):
    _local_paper(request, response)
    _guard_account(request, account_id)
    return _call(ledger.cancel_order, _db(request), account_id, order_id)


@router.post("/accounts/{account_id}/positions/{position_id}/close")
def close_pos(account_id: Annotated[str, Path(pattern=r"^ma_[a-f0-9]{32}$")], position_id: str,
              request: Request, response: Response, body: ClosePositionBody | None = None):
    _local_paper(request, response)
    _guard_account(request, account_id)
    return _call(ledger.close_position, _db(request), account_id, position_id,
                 quantity=body.quantity if body else None, source="manual")


@router.post("/accounts/{account_id}/automation", status_code=201)
def start_automation(account_id: Annotated[str, Path(pattern=r"^ma_[a-f0-9]{32}$")], body: AutomationStartBody,
                     request: Request, response: Response):
    _local_paper(request, response)
    _guard_account(request, account_id)
    return _call(
        engine.start_run, _db(request), account_id=account_id, strategy=body.strategy,
        interval=body.interval, risk_level=body.risk_level, symbols=body.symbols, config=body.config,
    )


@router.post("/runs/{run_id}/pause")
def pause_automation(run_id: Annotated[str, Path(pattern=r"^mar_[a-f0-9]{32}$")], request: Request, response: Response):
    _local_paper(request, response)
    _guard_run(request, run_id)
    return _call(engine.pause_run, _db(request), run_id)


@router.post("/runs/{run_id}/resume")
def resume_automation(run_id: Annotated[str, Path(pattern=r"^mar_[a-f0-9]{32}$")], request: Request, response: Response):
    _local_paper(request, response)
    _guard_run(request, run_id)
    return _call(engine.resume_run, _db(request), run_id)


@router.post("/runs/{run_id}/stop")
def stop_automation(run_id: Annotated[str, Path(pattern=r"^mar_[a-f0-9]{32}$")], request: Request, response: Response):
    _local_paper(request, response)
    _guard_run(request, run_id)
    return _call(engine.stop_run, _db(request), run_id)


@router.post("/runs/{run_id}/flatten")
def flatten_automation(run_id: Annotated[str, Path(pattern=r"^mar_[a-f0-9]{32}$")], request: Request, response: Response):
    _local_paper(request, response)
    _guard_run(request, run_id)
    return _call(engine.liquidate_run, _db(request), run_id)
