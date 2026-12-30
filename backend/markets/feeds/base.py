"""Shared pooled httpx2 HTTP client, circuit breakers, and secret-free feed health tracker (Prompt 100)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import logging
import threading
import time
from typing import Any

import httpx2 as httpx

log = logging.getLogger("bullward.markets.feeds")

HTTP_TIMEOUT = httpx.Timeout(8.0, connect=4.0)
HTTP_LIMITS = httpx.Limits(max_connections=20, max_keepalive_connections=10, keepalive_expiry=30.0)
USER_AGENT = "Bullward-Workstation/1.0 (local-research)"

_lock = threading.Lock()
_health: dict[str, dict[str, Any]] = {}
_breakers: dict[str, tuple[int, float]] = {}  # venue -> (consecutive_failures, open_until_monotonic)
_transport_override: Any = None


def install_transport(transport: Any | None) -> None:
    """Test hook for deterministic offline httpx2 MockTransport."""
    global _transport_override
    _transport_override = transport


def reset_state() -> None:
    with _lock:
        _health.clear()
        _breakers.clear()


def breaker_open(venue: str) -> bool:
    with _lock:
        entry = _breakers.get(venue)
        if not entry:
            return False
        return time.monotonic() < entry[1]


def note_ok(venue: str, *, mode: str = "public", detail: str = "Connected") -> None:
    with _lock:
        _breakers.pop(venue, None)
        _health[venue] = {
            "venue": venue, "status": "ok", "mode": mode, "detail": detail,
            "checked_at": datetime.now(UTC).isoformat(),
        }


def note_error(venue: str, reason: str, *, mode: str = "public", cooldown: float = 20.0) -> None:
    with _lock:
        fails, _ = _breakers.get(venue, (0, 0.0))
        fails += 1
        wait = min(300.0, cooldown * (2 ** min(fails - 1, 4)))
        _breakers[venue] = (fails, time.monotonic() + wait)
        _health[venue] = {
            "venue": venue, "status": "degraded", "mode": mode,
            "detail": str(reason)[:160],
            "cooldown_s": round(wait, 1),
            "checked_at": datetime.now(UTC).isoformat(),
        }


def all_health() -> dict[str, dict[str, Any]]:
    with _lock:
        return {k: dict(v) for k, v in _health.items()}


async def get_json(url: str, *, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None,
                   timeout: float = 8.0) -> Any:
    req_headers = {"Accept": "application/json", "User-Agent": USER_AGENT, **(headers or {})}
    async with httpx.AsyncClient(timeout=timeout, limits=HTTP_LIMITS, transport=_transport_override, follow_redirects=True) as client:
        resp = await client.get(url, params=params, headers=req_headers)
        resp.raise_for_status()
        return resp.json()


async def get_text(url: str, *, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None,
                   timeout: float = 8.0) -> str:
    req_headers = {"User-Agent": USER_AGENT, **(headers or {})}
    async with httpx.AsyncClient(timeout=timeout, limits=HTTP_LIMITS, transport=_transport_override, follow_redirects=True) as client:
        resp = await client.get(url, params=params, headers=req_headers)
        resp.raise_for_status()
        return resp.text
