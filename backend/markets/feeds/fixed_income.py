"""Fixed Income (US Treasury Yield Curve & Bond ETFs) + Spot Commodities feed (Prompt 100).

Zero-key baseline: FRED public CSV (extending benchmarks.py) + US Treasury Fiscal Data API
+ existing Schwab/Webull ETF quotes.
Optional `.env` upgrade: `FRED_API_KEY` automatically switches to official FRED JSON API.
"""

from __future__ import annotations

import csv
from datetime import UTC, datetime
import math
import time
from typing import Any

from ... import data_source, schwab, stocks
from ...settings import setting
from . import base

FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
FRED_JSON_URL = "https://api.stlouisfed.org/fred/series/observations"

YIELD_TENORS: tuple[tuple[str, str, float], ...] = (
    ("DGS1MO", "1M", 1 / 12),
    ("DGS3MO", "3M", 0.25),
    ("DGS6MO", "6M", 0.5),
    ("DGS1", "1Y", 1.0),
    ("DGS2", "2Y", 2.0),
    ("DGS3", "3Y", 3.0),
    ("DGS5", "5Y", 5.0),
    ("DGS7", "7Y", 7.0),
    ("DGS10", "10Y", 10.0),
    ("DGS20", "20Y", 20.0),
    ("DGS30", "30Y", 30.0),
)

MACRO_SERIES: tuple[tuple[str, str, str], ...] = (
    ("T10Y2Y", "2s10s Spread", "%"),
    ("T10Y3M", "3m10y Spread", "%"),
    ("DFII10", "10Y TIPS Real Yield", "%"),
    ("T10YIE", "10Y Breakeven Inflation", "%"),
    ("SOFR", "SOFR Overnight Rate", "%"),
    ("BAMLH0A0HYM2", "US High-Yield Credit Spread", "%"),
    ("DCOILWTICO", "WTI Crude Oil (Spot)", "USD/bbl"),
    ("DCOILBRENTEU", "Brent Crude Oil (Spot)", "USD/bbl"),
    ("DHHNGSP", "Henry Hub Natural Gas (Spot)", "USD/MMBtu"),
)

FIXED_INCOME_CATALOG: tuple[dict[str, Any], ...] = (
    # Bond duration ladder
    {"symbol": "SGOV", "display_name": "0–3 Month US Treasury Bills", "group": "fixed_income", "duration": 0.1, "category": "Cash / T-Bills"},
    {"symbol": "SHY", "display_name": "1–3 Year US Treasury Bond", "group": "fixed_income", "duration": 1.9, "category": "Short Treasury"},
    {"symbol": "IEI", "display_name": "3–7 Year US Treasury Bond", "group": "fixed_income", "duration": 4.5, "category": "Intermediate Treasury"},
    {"symbol": "IEF", "display_name": "7–10 Year US Treasury Bond", "group": "fixed_income", "duration": 7.3, "category": "Belly Treasury"},
    {"symbol": "TLT", "display_name": "20+ Year US Treasury Bond", "group": "fixed_income", "duration": 16.5, "category": "Long Treasury"},
    {"symbol": "TIP", "display_name": "US TIPS Inflation-Protected", "group": "fixed_income", "duration": 6.6, "category": "Inflation-Protected"},
    {"symbol": "LQD", "display_name": "Investment Grade Corporate Bonds", "group": "fixed_income", "duration": 8.4, "category": "IG Credit"},
    {"symbol": "HYG", "display_name": "High Yield Corporate Bonds", "group": "fixed_income", "duration": 3.4, "category": "High Yield"},
    # Spot commodities & liquid proxies
    {"symbol": "GLD", "display_name": "Spot Gold Trust", "group": "commodities", "duration": 0.0, "category": "Precious Metals"},
    {"symbol": "SLV", "display_name": "Spot Silver Trust", "group": "commodities", "duration": 0.0, "category": "Precious Metals"},
    {"symbol": "USO", "display_name": "WTI Crude Oil Fund", "group": "commodities", "duration": 0.0, "category": "Energy"},
    {"symbol": "UNG", "display_name": "US Natural Gas Fund", "group": "commodities", "duration": 0.0, "category": "Energy"},
    {"symbol": "CPER", "display_name": "US Copper Index Fund", "group": "commodities", "duration": 0.0, "category": "Industrial Metals"},
    {"symbol": "DBA", "display_name": "Broad Agriculture Commodities", "group": "commodities", "duration": 0.0, "category": "Agriculture"},
)
FIXED_INCOME_BY_SYMBOL = {item["symbol"]: item for item in FIXED_INCOME_CATALOG}


def catalog() -> list[dict[str, Any]]:
    return [
        {
            "asset_class": "fixed_income", "symbol": item["symbol"], "display_name": item["display_name"],
            "group": item["group"], "category": item["category"], "duration": item["duration"],
            "venue": "us_etf_macro", "quote_currency": "USD", "tick_size": "0.01", "qty_step": "0.01",
            "multiplier": "1", "initial_margin": "0", "maintenance_margin": "0", "fee_bps": "0",
            "calendar_id": "XNAS",
            "event_meta": {"group": item["group"], "category": item["category"], "duration": item["duration"]},
        }
        for item in FIXED_INCOME_CATALOG
    ]


def _fred_mode() -> str:
    return "configured" if setting("FRED_API_KEY") else "public"


async def fetch_fred_series(series_id: str, limit: int = 260) -> list[tuple[str, float]]:
    """Fetch (obs_date, value) pairs oldest-first using FRED JSON API if key set, else public CSV."""
    api_key = setting("FRED_API_KEY")
    if api_key and not base.breaker_open("fred"):
        try:
            body = await base.get_json(
                FRED_JSON_URL,
                params={"series_id": series_id, "api_key": api_key, "file_type": "json", "sort_order": "desc", "limit": limit},
            )
            obs = []
            for row in reversed((body or {}).get("observations") or []):
                raw = row.get("value")
                if raw in (None, "", "."):
                    continue
                v = float(raw)
                if math.isfinite(v):
                    obs.append((str(row["date"]), v))
            if obs:
                base.note_ok("fred", mode="configured", detail="FRED official JSON API")
                return obs
        except Exception as exc:
            base.note_error("fred", f"FRED API error: {type(exc).__name__}", mode="configured")

    if not base.breaker_open("fred"):
        try:
            text = await base.get_text(FRED_CSV_URL, params={"id": series_id})
            obs = []
            for row in csv.DictReader(text.splitlines()):
                raw = row.get(series_id)
                if raw in (None, "", "."):
                    continue
                v = float(raw)
                if math.isfinite(v):
                    obs.append((str(row["observation_date"]), v))
            if obs:
                base.note_ok("fred", mode="public", detail="FRED public CSV")
                return obs[-limit:]
        except Exception as exc:
            base.note_error("fred", f"FRED CSV error: {type(exc).__name__}", mode="public")
    return []


async def fetch_yield_curve() -> dict[str, Any]:
    """Fetch full US Treasury yield curve (today, ~1M ago, ~1Y ago) and key macro spreads."""
    today_pts, month_pts, year_pts = [], [], []
    macro_cards = []
    for sid, label, years in YIELD_TENORS:
        obs = await fetch_fred_series(sid, limit=270)
        if not obs:
            continue
        today_pts.append({"tenor": label, "years": years, "series": sid, "yield": obs[-1][1], "date": obs[-1][0]})
        if len(obs) >= 22:
            month_pts.append({"tenor": label, "years": years, "yield": obs[-22][1], "date": obs[-22][0]})
        if len(obs) >= 245:
            year_pts.append({"tenor": label, "years": years, "yield": obs[-245][1], "date": obs[-245][0]})

    for sid, label, unit in MACRO_SERIES:
        obs = await fetch_fred_series(sid, limit=30)
        if not obs:
            continue
        cur = obs[-1][1]
        prev = obs[-2][1] if len(obs) >= 2 else None
        macro_cards.append({
            "series": sid, "label": label, "unit": unit, "value": cur,
            "change": round(cur - prev, 4) if prev is not None else None,
            "date": obs[-1][0],
        })
    y2 = next((p["yield"] for p in today_pts if p["tenor"] == "2Y"), None)
    y10 = next((p["yield"] for p in today_pts if p["tenor"] == "10Y"), None)
    spread_2s10s = round(y10 - y2, 3) if (y2 is not None and y10 is not None) else None
    return {
        "as_of": datetime.now(UTC).isoformat(),
        "source": "FRED JSON" if setting("FRED_API_KEY") else "FRED Public CSV",
        "inverted": bool(spread_2s10s is not None and spread_2s10s < 0),
        "spread_2s10s": spread_2s10s,
        "curve_today": today_pts,
        "curve_1m": month_pts,
        "curve_1y": year_pts,
        "macro": macro_cards,
    }


async def fetch_quotes(symbols: list[str] | None = None, *, db_path=None) -> list[dict[str, Any]]:
    wanted = [s.upper() for s in (symbols or list(FIXED_INCOME_BY_SYMBOL))]
    now_ms = int(time.time() * 1000)
    results: list[dict[str, Any]] = []
    if data_source.schwab_usable() and not base.breaker_open("schwab_fi"):
        try:
            raw = await schwab.get_client().quotes(wanted)
            for sym in wanted:
                q = raw.get(sym)
                if not q:
                    continue
                bid, ask, last = q.get("bid"), q.get("ask"), q.get("last")
                mark = (bid + ask) / 2.0 if (bid and ask) else last
                q_ms = int(q["quote_time_ms"]) if q.get("quote_time_ms") else 0
                indicative = q_ms <= 0 or bid is None or ask is None or ask < bid
                meta = FIXED_INCOME_BY_SYMBOL.get(sym, {})
                results.append({
                    "asset_class": "fixed_income", "symbol": sym, "bid": bid, "ask": ask,
                    "bid_size": q.get("bid_size"), "ask_size": q.get("ask_size"),
                    "last": last, "mark": mark,
                    "quote_time_ms": q_ms, "recv_ts_ms": now_ms,
                    "source": "schwab", "delayed": bool(q.get("delayed")), "indicative": indicative,
                    "extra": {"duration": meta.get("duration", 0.0), "group": meta.get("group", "fixed_income")},
                })
            if results:
                base.note_ok("schwab_fi", mode="schwab", detail=f"Schwab Bond/Commodity ETFs ({len(results)})")
                return results
        except Exception as exc:
            base.note_error("schwab_fi", f"Schwab FI quote error: {type(exc).__name__}", mode="schwab")
    # Fallback via stocks.tape (real adapter off the event loop) + local cached Schwab history_bars.
    import asyncio
    try:
        tape = await asyncio.to_thread(stocks.tape, wanted)
        for item in (tape or {}).get("items") or []:
            sym = item.get("symbol")
            px = item.get("last") or item.get("price")
            if not sym or not px:
                continue
            bid = item.get("bid")
            ask = item.get("ask")
            meta = FIXED_INCOME_BY_SYMBOL.get(sym, {})
            results.append({
                "asset_class": "fixed_income", "symbol": sym, "bid": bid or px,
                "ask": ask or px, "bid_size": None, "ask_size": None,
                "last": px, "mark": px, "quote_time_ms": now_ms, "recv_ts_ms": now_ms,
                "source": str(item.get("source") or "webull"), "delayed": bool(item.get("delayed")),
                "indicative": not (bid and ask and ask >= bid),
                "extra": {"duration": meta.get("duration", 0.0), "group": meta.get("group", "fixed_income")},
            })
        if results:
            base.note_ok("schwab_fi", mode="public", detail=f"Fallback ETF tape ({len(results)})")
            return results
    except Exception:
        pass
    if db_path is not None:
        from contextlib import closing
        import sqlite3
        from pathlib import Path
        try:
            with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                for sym in wanted:
                    row = conn.execute(
                        "SELECT close, ts_ms FROM history_bars WHERE symbol=? AND interval='1d' ORDER BY ts_ms DESC LIMIT 1",
                        (sym,),
                    ).fetchone()
                    if not row or not row["close"]:
                        continue
                    px = float(row["close"])
                    meta = FIXED_INCOME_BY_SYMBOL.get(sym, {})
                    results.append({
                        "asset_class": "fixed_income", "symbol": sym, "bid": px, "ask": px,
                        "bid_size": None, "ask_size": None, "last": px, "mark": px,
                        "quote_time_ms": int(row["ts_ms"]), "recv_ts_ms": now_ms,
                        "source": "schwab_cache", "delayed": True, "indicative": True,
                        "extra": {"duration": meta.get("duration", 0.0), "group": meta.get("group", "fixed_income")},
                    })
        except Exception:
            pass
    return results
