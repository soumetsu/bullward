"""Events (Prediction Markets) feed: Kalshi v2 public REST + Polymarket Gamma/CLOB public REST (Prompt 100).

Zero-key public baseline for market discovery, binary YES/NO quotes, resolution rules, contract
settlement lookup, and probability history. Optional `.env` upgrade: `KALSHI_API_KEY_ID`.
All market titles, descriptions, and resolution rules are treated strictly as untrusted data.
"""

from __future__ import annotations

from datetime import UTC, datetime
import json
import re
import time
from typing import Any

from ...settings import setting
from . import base

KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"
POLY_GAMMA = "https://gamma-api.polymarket.com"
POLY_CLOB = "https://clob.polymarket.com"

_WS = re.compile(r"\s+")


def _clean(text: Any, limit: int = 400) -> str:
    return _WS.sub(" ", str(text or "")).strip()[:limit]


def _parse_dollars(value: Any) -> float | None:
    """Parse an explicit dollar-denominated probability in (0.00, 1.00) without cent heuristics."""
    if value is None or value == "":
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if not (0.0 < v < 1.0):
        return None
    return round(max(0.01, min(0.99, v)), 4)


def _parse_cents(value: Any) -> float | None:
    """Parse an explicit integer-cent Kalshi price in 1..99 strictly as cents / 100 (1 -> 0.01, never 0.99)."""
    if value is None or value == "":
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if not (0.0 < v < 100.0):
        return None
    return round(max(0.01, min(0.99, v / 100.0)), 4)


def _kalshi_price(market: dict[str, Any], dollar_key: str, cent_key: str) -> float | None:
    if market.get(dollar_key) not in (None, ""):
        return _parse_dollars(market.get(dollar_key))
    if market.get(cent_key) not in (None, ""):
        return _parse_cents(market.get(cent_key))
    return None


def _kalshi_mode() -> str:
    return "configured" if setting("KALSHI_API_KEY_ID") else "public"


def _normalize_kalshi_market(m: dict[str, Any], now_ms: int) -> dict[str, Any] | None:
    ticker = _clean(m.get("ticker"), 80)
    if not ticker:
        return None
    yes_bid = _kalshi_price(m, "yes_bid_dollars", "yes_bid")
    yes_ask = _kalshi_price(m, "yes_ask_dollars", "yes_ask")
    last = _kalshi_price(m, "last_price_dollars", "last_price")
    has_two_sided = yes_bid is not None and yes_ask is not None and yes_ask >= yes_bid
    mark = round((yes_bid + yes_ask) / 2.0, 4) if has_two_sided else (last or yes_ask or yes_bid or 0.5)
    cat = _clean(m.get("category") or m.get("event_ticker", "").split("-")[0] or "Macro", 40)
    status_raw = str(m.get("status") or "open").lower()
    result_raw = str(m.get("result") or "").lower()
    if result_raw in ("yes", "no") and status_raw in ("settled", "finalized", "closed", "determined"):
        status = f"settled_{result_raw}"
    elif result_raw in ("yes", "no"):
        status = f"settled_{result_raw}"
    elif status_raw in ("active", "open"):
        status = "open"
    else:
        status = status_raw
    return {
        "asset_class": "events",
        "symbol": ticker,
        "display_name": _clean(m.get("title") or m.get("subtitle") or ticker, 140),
        "venue": "kalshi",
        "category": cat,
        "bid": yes_bid, "ask": yes_ask, "last": last or mark, "mark": mark,
        "no_bid": round(1.0 - yes_ask, 4) if yes_ask is not None else None,
        "no_ask": round(1.0 - yes_bid, 4) if yes_bid is not None else None,
        "volume_24h": float(m.get("volume_24h") or m.get("volume") or 0),
        "liquidity": float(m.get("liquidity") or m.get("open_interest") or 0),
        "close_time": m.get("close_time") or m.get("expiration_time"),
        "resolution_source": _clean(m.get("rules_primary") or "Kalshi CFTC Exchange Rules", 260),
        "resolution_rules": _clean(f"{m.get('rules_primary') or ''} {m.get('rules_secondary') or ''}", 500),
        "status": status,
        "indicative": not has_two_sided,
        "quote_time_ms": now_ms, "recv_ts_ms": now_ms, "source": "kalshi",
    }


async def fetch_kalshi_markets(limit: int = 24, category: str | None = None) -> list[dict[str, Any]]:
    if base.breaker_open("kalshi"):
        return []
    now_ms = int(time.time() * 1000)
    try:
        data = await base.get_json(f"{KALSHI_BASE}/markets", params={"status": "open", "limit": min(100, max(10, limit * 2))})
        raw_markets = (data or {}).get("markets") or []
        items = []
        for m in raw_markets:
            item = _normalize_kalshi_market(m, now_ms)
            if not item:
                continue
            if category and category.lower() != "all" and category.lower() not in item["category"].lower():
                continue
            items.append(item)
        items.sort(key=lambda x: -float(x["volume_24h"] or 0))
        base.note_ok("kalshi", mode=_kalshi_mode(), detail=f"Kalshi public v2 ({len(items)} markets)")
        return items[:limit]
    except Exception as exc:
        base.note_error("kalshi", f"Kalshi error: {type(exc).__name__}", mode=_kalshi_mode())
        return []


def _normalize_polymarket_market(m: dict[str, Any], now_ms: int) -> dict[str, Any] | None:
    slug = _clean(m.get("slug") or m.get("conditionId") or "", 88)
    if not slug:
        return None
    prices_raw = m.get("outcomePrices")
    if isinstance(prices_raw, str):
        try:
            prices_raw = json.loads(prices_raw)
        except ValueError:
            prices_raw = []
    outcomes_raw = m.get("outcomes")
    if isinstance(outcomes_raw, str):
        try:
            outcomes_raw = json.loads(outcomes_raw)
        except ValueError:
            outcomes_raw = []
    yes_p = _parse_dollars(prices_raw[0]) if isinstance(prices_raw, list) and prices_raw else None
    real_bid = _parse_dollars(m.get("bestBid"))
    real_ask = _parse_dollars(m.get("bestAsk"))
    has_real_book = real_bid is not None and real_ask is not None and real_ask >= real_bid
    # Never fabricate executable L1 book: mark indicative=True when real bestBid/bestAsk are absent.
    mark = round((real_bid + real_ask) / 2.0, 4) if has_real_book else (yes_p or 0.5)
    cat = _clean(m.get("category") or "Markets", 40)
    tokens = m.get("clobTokenIds")
    if isinstance(tokens, str):
        try:
            tokens = json.loads(tokens)
        except ValueError:
            tokens = []
    yes_token = str(tokens[0]) if isinstance(tokens, list) and tokens else None
    # Detect final settlement from Gamma closed/resolved state and outcome prices [1, 0] or [0, 1].
    status = "open"
    closed_flag = bool(m.get("closed"))
    resolved_flag = bool(m.get("umaResolutionStatus") == "resolved" or m.get("resolved") or closed_flag)
    if resolved_flag and isinstance(prices_raw, list) and len(prices_raw) >= 2:
        try:
            p0, p1 = float(prices_raw[0]), float(prices_raw[1])
            if p0 >= 0.999 and p1 <= 0.001:
                status = "settled_yes"
            elif p1 >= 0.999 and p0 <= 0.001:
                status = "settled_no"
            elif closed_flag:
                status = "closed"
        except (TypeError, ValueError):
            if closed_flag:
                status = "closed"
    return {
        "asset_class": "events",
        "symbol": f"PM:{slug[:72]}",
        "slug": slug,
        "display_name": _clean(m.get("question") or slug, 140),
        "venue": "polymarket",
        "category": cat,
        "bid": real_bid, "ask": real_ask, "last": mark, "mark": mark,
        "no_bid": round(1.0 - real_ask, 4) if real_ask is not None else None,
        "no_ask": round(1.0 - real_bid, 4) if real_bid is not None else None,
        "volume_24h": float(m.get("volume24hr") or m.get("volumeNum") or 0),
        "liquidity": float(m.get("liquidityNum") or m.get("liquidity") or 0),
        "close_time": m.get("endDate") or m.get("endDateIso"),
        "resolution_source": _clean(m.get("resolutionSource") or "Polymarket UMA Oracle", 260),
        "resolution_rules": _clean(m.get("description") or "", 500),
        "yes_token": yes_token,
        "status": status,
        "indicative": not has_real_book,
        "quote_time_ms": now_ms, "recv_ts_ms": now_ms, "source": "polymarket",
    }


async def fetch_polymarket_markets(limit: int = 24, category: str | None = None) -> list[dict[str, Any]]:
    if base.breaker_open("polymarket"):
        return []
    now_ms = int(time.time() * 1000)
    try:
        rows = await base.get_json(f"{POLY_GAMMA}/markets", params={"active": "true", "closed": "false", "limit": min(100, limit * 2)})
        if not isinstance(rows, list):
            return []
        items = []
        for m in rows:
            item = _normalize_polymarket_market(m, now_ms)
            if not item:
                continue
            if category and category.lower() != "all" and category.lower() not in item["category"].lower():
                continue
            items.append(item)
        items.sort(key=lambda x: -float(x["volume_24h"] or 0))
        base.note_ok("polymarket", mode="public", detail=f"Polymarket Gamma/CLOB ({len(items)} markets)")
        return items[:limit]
    except Exception as exc:
        base.note_error("polymarket", f"Polymarket error: {type(exc).__name__}", mode="public")
        return []


async def fetch_contract_resolution(symbol: str, *, venue: str | None = None) -> dict[str, Any] | None:
    """Query a specific held contract (including closed/settled ones) for live quote and final outcome."""
    now_ms = int(time.time() * 1000)
    sym = str(symbol or "").strip()
    is_poly = (venue == "polymarket") or sym.upper().startswith("PM:")
    if is_poly:
        if base.breaker_open("polymarket"):
            return None
        slug = sym[3:] if sym.upper().startswith("PM:") else sym
        try:
            rows = await base.get_json(f"{POLY_GAMMA}/markets", params={"slug": slug})
            if isinstance(rows, list) and rows:
                return _normalize_polymarket_market(rows[0], now_ms)
        except Exception as exc:
            base.note_error("polymarket", f"Polymarket contract lookup error: {type(exc).__name__}", mode="public")
        return None
    if base.breaker_open("kalshi"):
        return None
    try:
        data = await base.get_json(f"{KALSHI_BASE}/markets/{sym}")
        raw = (data or {}).get("market") or data
        if isinstance(raw, dict) and raw.get("ticker"):
            return _normalize_kalshi_market(raw, now_ms)
    except Exception as exc:
        base.note_error("kalshi", f"Kalshi contract lookup error: {type(exc).__name__}", mode=_kalshi_mode())
    return None


async def discover_events(*, venue: str = "all", category: str = "all", query: str = "", limit: int = 30) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    if venue in ("all", "kalshi"):
        results.extend(await fetch_kalshi_markets(limit=limit, category=category))
    if venue in ("all", "polymarket"):
        results.extend(await fetch_polymarket_markets(limit=limit, category=category))
    q = query.strip().lower()
    if q:
        results = [
            item for item in results
            if q in item["symbol"].lower() or q in item["display_name"].lower() or q in item["category"].lower()
        ]
    results.sort(key=lambda x: -float(x.get("volume_24h") or 0))
    return results[:limit]


async def fetch_probability_history(symbol: str, *, yes_token: str | None = None) -> tuple[list[dict[str, Any]], str]:
    """Fetch historical YES probability series as OHLC bars for BullChart."""
    if yes_token and not base.breaker_open("polymarket"):
        try:
            body = await base.get_json(f"{POLY_CLOB}/prices-history", params={"market": yes_token, "interval": "1w", "fidelity": 60})
            pts = (body or {}).get("history") or []
            bars = []
            for pt in pts[-200:]:
                p = _parse_dollars(pt.get("p"))
                t = pt.get("t")
                if p is None or not t:
                    continue
                ts = datetime.fromtimestamp(int(t), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                bars.append({"timestamp": ts, "open": p, "high": p, "low": p, "close": p, "volume": 0, "ended": True})
            if bars:
                return bars, "polymarket"
        except Exception:
            pass
    return [], "unavailable"
