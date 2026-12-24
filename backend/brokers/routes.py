"""Read-only routes for linked brokerage accounts, mounted under ``/api/live`` by ``backend/main.py``.

Every route needs the owner's scope: the accounts that the signed-in profile has linked, as provider -> fingerprints.
``main.py`` overrides ``get_live_scope`` with ``live_routes``' dependency, which checks the password-protected session and
the LIVE environment and reads the active broker rows of that profile. Without that override every request is refused.

An account outside the scope does not exist here: it is a 404 without a request to any broker. Accounts appear as
fingerprints and masks. Broker order ids are replaced by a keyed ``ref``. Amounts are decimal strings.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Response

from .identity import mask
from .service import get_service

LiveScope = Mapping[str, frozenset[str]]        # provider -> fingerprints of the accounts this owner has linked


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


def get_live_scope() -> LiveScope:
    """Refuses everything. Set ``app.dependency_overrides[get_live_scope]`` to the app's own check."""
    raise HTTPException(403, "Live brokerage accounts are not available.")


router = APIRouter(prefix="/api/live/brokers", dependencies=[Depends(_no_store)])
Scope = Annotated[LiveScope, Depends(get_live_scope)]
Fingerprint = Annotated[str, Path(pattern=r"^[0-9a-f]{64}$")]


def public(value):
    """JSON-ready copy of adapter data without broker order ids."""
    if is_dataclass(value):
        return {item.name: public(getattr(value, item.name)) for item in fields(value) if item.repr}       # the others are memory only
    if isinstance(value, dict):
        return {key: public(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [public(item) for item in value]
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _provider(snapshot) -> dict:
    return public({"provider": snapshot.provider, "state": snapshot.state, "message": snapshot.message,
                   "as_of": snapshot.as_of})


@router.get("/status")
async def status(scope: Scope):
    return {"providers": [{**_provider(snapshot), "accounts": len(snapshot.accounts)}
                          for snapshot in await get_service().snapshots(scope)]}


@router.get("/accounts")
async def accounts(scope: Scope):
    return {"providers": [{**_provider(snapshot), "accounts": [
        {**public(row.account), "state": row.state, "sections": public(row.sections), "problems": public(row.problems),
         "capabilities": public(row.capabilities)} for row in snapshot.accounts]}
        for snapshot in await get_service().snapshots(scope)]}


async def _section(scope: LiveScope, fingerprint: str, name: str) -> dict:
    """One section of one account, with its own state, message and time. A failed read is a normal answer with null data.
    Without any row (disconnected, or the login itself failed) the provider's state stands in."""
    provider = next((provider for provider, linked in scope.items() if fingerprint in linked), None)
    service = get_service()
    if provider not in service.adapters:
        raise HTTPException(404, "This brokerage account is not linked.")
    snapshot = await service.snapshot(provider, linked=scope[provider])
    row = next((row for row in snapshot.accounts if row.account.fingerprint == fingerprint), None)
    entry = service.identities.resolve(provider, fingerprint) or {}
    shown = row.account.mask if row else mask(entry.get("number") or entry.get("id"))
    source = row.sections[name] if row else snapshot
    data = getattr(row, name) if row else None
    body = {"provider": snapshot.provider, "fingerprint": fingerprint, "mask": shown, "state": source.state,
            "message": source.message, "as_of": public(source.as_of)}
    if name == "balances":
        return {**body, name: public(data)}
    return {**body, name: public(data.rows) if data else None, "complete": data.complete if data else False}


@router.get("/accounts/{fingerprint}/balances")
async def balances(fingerprint: Fingerprint, scope: Scope):
    return await _section(scope, fingerprint, "balances")


@router.get("/accounts/{fingerprint}/positions")
async def positions(fingerprint: Fingerprint, scope: Scope):
    return await _section(scope, fingerprint, "positions")


@router.get("/accounts/{fingerprint}/orders")
async def orders(fingerprint: Fingerprint, scope: Scope):
    return await _section(scope, fingerprint, "orders")
