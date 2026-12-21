"""HTTP routes for Tier-2 AI provider routing (backend/ai_router.py).

GET  /api/ai/providers          each task's provider and fallback, the daily cap, today's usage, breaker state
PUT  /api/ai/providers          change one task's provider or fallback, or the cap (local dashboard only)
GET  /api/ai/providers/health   DeepSeek /models and /user/balance plus OpenAI key presence (cached, no tokens)

No response ever contains an API key. Settings writes are short SQLite transactions; no DDL runs here.
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import ai_router, auth, quick_scanner, scanner_membership

router = APIRouter(prefix="/api/ai")


class ProviderUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task: Literal[tuple(ai_router.TASKS)] | None = None
    provider: Literal[ai_router.PROVIDERS] | None = None
    fallback: Literal[ai_router.FALLBACKS] | None = None
    daily_cap_usd: float | None = Field(default=None, ge=0, le=ai_router.MAX_DAILY_CAP_USD)

    @model_validator(mode="after")
    def _check(self):
        if self.task is None and (self.provider is not None or self.fallback is not None):
            raise ValueError("Name the task to change its provider or fallback.")
        if self.task is not None and self.provider is None and self.fallback is None:
            raise ValueError("Choose a provider or fallback for the task.")
        if self.task is None and self.daily_cap_usd is None:
            raise ValueError("Nothing to change.")
        return self


@router.get("/providers")
async def providers(response: Response):
    response.headers["Cache-Control"] = "no-store"
    try:
        return await asyncio.to_thread(ai_router.task_settings)
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="AI settings database is unavailable.") from None


@router.put("/providers")
async def update_providers(update: ProviderUpdate, request: Request, response: Response):
    from .main import require_local_dashboard
    require_local_dashboard(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        await asyncio.to_thread(ai_router.update_settings, task=update.task, provider=update.provider,
                                fallback=update.fallback, daily_cap_usd=update.daily_cap_usd)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="AI settings could not be saved.") from None
    return await providers(response)


@router.get("/providers/health")
async def provider_health(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await ai_router.health()


class ScannerUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = None
    minutes: int | None = Field(default=None, ge=2, le=30)


@router.get("/scanner/settings")
def scanner_settings(request: Request):
    return quick_scanner.settings(request.app.state.feed.db_path)


@router.put("/scanner/settings")
def update_scanner(update: ScannerUpdate, request: Request):
    from .main import require_local_dashboard
    require_local_dashboard(request)
    try:
        return quick_scanner.update_settings(request.app.state.feed.db_path, update.enabled, update.minutes)
    except sqlite3.Error:
        raise HTTPException(503, "Scanner settings could not be saved.") from None


def _scanner_profile(request, profile):
    db = request.app.state.feed.db_path
    try:
        auth.require_profile_write(db, profile, request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from None
    return db


@router.get("/scanner/{profile}")
def scanner_run(profile: UUID, request: Request):
    return quick_scanner.latest_run(_scanner_profile(request, str(profile)), str(profile))


@router.post("/scanner/{profile}")
async def start_scan(profile: UUID, request: Request):
    from .main import require_local_dashboard
    require_local_dashboard(request)
    owner = str(profile)
    db = await asyncio.to_thread(_scanner_profile, request, owner)
    try:
        return await quick_scanner.scan(db, owner, manual=True)
    except quick_scanner.ScanUnavailable as error:
        raise HTTPException(429, str(error)) from None
    except sqlite3.Error:
        raise HTTPException(503, "Scanner database is unavailable.") from None


class ScannerMembershipUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: UUID
    enabled: bool = Field(strict=True)


@router.get("/scanner/{profile}/portfolios/{book}")
def scanner_portfolio(profile: UUID, book: UUID | Literal["live"], request: Request):
    db = _scanner_profile(request, str(profile))
    try:
        with closing(quick_scanner._connect(db)) as connection:
            return scanner_membership.portfolio_state(connection, str(profile), str(book))
    except LookupError as error:
        raise HTTPException(404, str(error)) from None


@router.put("/scanner/{profile}/portfolios/{book}")
def update_scanner_portfolio(profile: UUID, book: UUID | Literal["live"],
                             update: ScannerMembershipUpdate, request: Request):
    from .main import require_local_dashboard
    require_local_dashboard(request)
    db = _scanner_profile(request, str(profile))
    try:
        auth.require_book_write(db, str(book), request.cookies.get(auth.COOKIE_NAME))
        return scanner_membership.update(db, str(profile), str(book), str(update.run_id), update.enabled)
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from None
    except LookupError as error:
        raise HTTPException(404, str(error)) from None
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
