"""HTTP routes for the stock and option contract analyzer (decision support on paper; no orders).

POST /api/analyze          strict request validation, then analyzer.analyze (see backend/analyzer.py)
GET  /api/analyze/reasons  the pre-made reason list with labels
POST /api/analyze/holdings a check of everything one paper portfolio holds (see backend/portfolio_review.py)
"""

from __future__ import annotations

import asyncio
import math
import re
from datetime import date, datetime, timedelta
from pathlib import Path
import sqlite3
from typing import Annotated, Literal, Union

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import analyzer, auth, portfolio_review
from .timeframes import EASTERN

router = APIRouter(prefix="/api")

REQUEST_BUDGET_SECONDS = analyzer.FACTS_BUDGET_SECONDS + analyzer.MODEL_TIMEOUT_SECONDS + 3.0
MAX_EXPIRY_YEARS = 3
STOCK_SYMBOL = re.compile(r"^[A-Z]{1,5}(?:[.\-][A-Z]{1,2})?$")
OPTION_ROOT = re.compile(r"^[A-Z]{1,5}(?:\.[A-Z])?$")      # OCC roots are at most six characters
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
UUID_OR_LIVE = r"^(live|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
Reason = Literal[tuple(analyzer.REASONS)]

_sources: analyzer.Sources | None = None


def set_sources(sources: analyzer.Sources | None) -> None:
    """Test hook: data sources and model used by POST /api/analyze (None restores the real ones)."""
    global _sources
    _sources = sources


def _symbol(value, pattern, what):
    if not isinstance(value, str):
        raise ValueError(f"{what} must be text.")
    text = value.strip().upper()
    if not pattern.fullmatch(text):
        raise ValueError(f"{what} must be a plain US ticker such as AAPL or BRK.B.")
    return text


class StockTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["stock"]
    symbol: str

    @field_validator("symbol", mode="before")
    @classmethod
    def _check_symbol(cls, value):
        return _symbol(value, STOCK_SYMBOL, "symbol")


class OptionTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["option"]
    underlying: str
    expiry: str
    strike: float = Field(gt=0, lt=analyzer.MAX_STRIKE)
    right: Literal["call", "put"]

    @field_validator("underlying", mode="before")
    @classmethod
    def _check_underlying(cls, value):
        return _symbol(value, OPTION_ROOT, "underlying")

    @field_validator("expiry", mode="before")
    @classmethod
    def _check_expiry(cls, value):
        if not isinstance(value, str) or not ISO_DATE.fullmatch(value.strip()):
            raise ValueError("expiry must be a date written YYYY-MM-DD.")
        try:
            day = date.fromisoformat(value.strip())
        except ValueError:
            raise ValueError("expiry is not a real calendar date.") from None
        today = datetime.now(EASTERN).date()
        if day < today:
            raise ValueError("expiry is in the past.")
        if day > today + timedelta(days=366 * MAX_EXPIRY_YEARS):
            raise ValueError(f"expiry is more than {MAX_EXPIRY_YEARS} years away.")
        return day.isoformat()

    @field_validator("strike", mode="before")
    @classmethod
    def _check_strike(cls, value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("strike must be a number.")
        if not math.isfinite(float(value)):
            raise ValueError("strike must be finite.")
        if abs(round(float(value) * 1000) - float(value) * 1000) > 1e-6:
            raise ValueError("strike allows at most three decimals.")
        # Rounded, so 249.9999999999 becomes 250.0 (the OCC code and the chain lookup use the same strike).
        return round(float(value), 3)


Target = Annotated[Union[StockTarget, OptionTarget], Field(discriminator="kind")]


class AnalyzeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    targets: list[Target] = Field(min_length=1, max_length=analyzer.MAX_TARGETS)
    horizon: Literal["scalp", "intraday", "swing", "long_term"]
    hold_days: int | None = Field(default=None, ge=1, le=analyzer.LONG_TERM_MAX_HOLD_DAYS, strict=True)
    reasons: list[Reason] = Field(default_factory=list, max_length=analyzer.MAX_REASONS)
    reasoning: str = Field(default="", max_length=analyzer.MAX_REASONING_CHARS)
    side: Literal["long", "short"] = "long"
    mode: Literal["portfolio", "stock_only"] = "portfolio"
    portfolio_id: str | None = Field(default=None, pattern=UUID_OR_LIVE)
    refresh_history: bool = False

    @model_validator(mode="after")
    def _consistent(self):
        if len(set(self.reasons)) != len(self.reasons):
            raise ValueError("reasons must not repeat.")
        if self.horizon != "long_term" and self.hold_days is not None and self.hold_days > analyzer.MAX_HOLD_DAYS:
            raise ValueError(f"hold_days above {analyzer.MAX_HOLD_DAYS} needs the long_term horizon.")
        if self.side == "short" and any(t.kind == "option" for t in self.targets):
            raise ValueError("Options are long call or long put only; use side long.")
        if self.mode == "stock_only" and self.portfolio_id is not None:
            raise ValueError("portfolio_id cannot be used in stock_only mode.")
        keys = [tuple(sorted(t.model_dump().items())) for t in self.targets]
        if len(set(keys)) != len(keys):
            raise ValueError("targets must not repeat.")
        return self

    def to_request(self) -> dict:
        targets = []
        for target in self.targets:
            item = target.model_dump()
            if item["kind"] == "stock":
                item["side"] = self.side
            targets.append(item)
        return {"targets": targets, "horizon": self.horizon, "hold_days": self.hold_days,
                "reasons": list(self.reasons), "reasoning": self.reasoning, "side": self.side,
                "mode": self.mode, "portfolio_id": None if self.mode == "stock_only" else self.portfolio_id,
                "refresh_history": self.refresh_history}


def _authorize_portfolio(db_path, portfolio_id: str, request: Request) -> None:
    """Enforce session ownership when analyzing against a credential-protected portfolio.

    Fails closed on any SQLite error so a transient lock or unreadable database can never
    bypass ownership checks and proceed to portfolio reads.
    """
    path = Path(db_path)
    try:
        auth.require_book_write(path, str(portfolio_id), request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from None
    except sqlite3.Error:
        raise HTTPException(503, "Portfolio authorization could not be verified. Retry shortly.") from None


@router.get("/analyze/reasons")
def analyze_reasons():
    return {"reasons": [{"value": key, "label": label} for key, label in analyzer.REASONS.items()],
            "max_reasons": analyzer.MAX_REASONS, "max_reasoning_chars": analyzer.MAX_REASONING_CHARS}


@router.post("/analyze")
async def analyze(body: AnalyzeRequest, request: Request, response: Response):
    """Decision support only: reads data, applies the deterministic gate and sizing, asks the Tier 2 model once,
    and returns verdicts. Never places, routes or previews an order."""
    from .main import require_local_dashboard
    require_local_dashboard(request)
    db_path = request.app.state.feed.db_path
    if body.mode == "portfolio":
        _authorize_portfolio(db_path, body.portfolio_id or "live", request)
    response.headers["Cache-Control"] = "no-store"
    try:
        return await asyncio.wait_for(
            analyzer.analyze(body.to_request(), db_path=db_path, sources=_sources,
                             use_cache=not body.refresh_history),
            REQUEST_BUDGET_SECONDS)
    except asyncio.TimeoutError:
        raise HTTPException(504, "The analysis took too long. Retry shortly.") from None
    except analyzer.AnalyzerBusy:
        raise HTTPException(429, "Too many analyses are running. Retry in a few seconds.",
                            headers={"Retry-After": str(analyzer.AnalyzerBusy.retry_after)}) from None


class HoldingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    portfolio_id: str = Field(pattern=UUID_OR_LIVE)


async def holdings_answer(db_path, account, environment="paper"):
    """The check of an account that the caller may read. Shared with the LIVE route."""
    try:
        return await portfolio_review.review(db_path, account, environment=environment)
    except analyzer.AnalyzerBusy:
        raise HTTPException(429, "Too many analyses are running. Retry in a few seconds.",
                            headers={"Retry-After": str(analyzer.AnalyzerBusy.retry_after)}) from None


@router.post("/analyze/holdings")
async def analyze_holdings(body: HoldingsRequest, request: Request, response: Response):
    """Decision support only. Fixed rules judge every stock the portfolio holds; the model only explains the result."""
    from .main import require_local_dashboard
    require_local_dashboard(request)
    db_path = request.app.state.feed.db_path
    await asyncio.to_thread(_authorize_portfolio, db_path, body.portfolio_id, request)
    response.headers["Cache-Control"] = "no-store"
    try:
        account = await asyncio.to_thread(portfolio_review.paper_account, db_path, body.portfolio_id)
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    return await holdings_answer(db_path, account)
