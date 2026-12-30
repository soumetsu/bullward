"""CME Micro & E-Mini Futures catalog, rollover calendar, and Schwab Market Data feed (Prompt 100).

Uses existing Schwab OAuth Market Data (`/marketdata/v1/quotes`) for live L1 futures quotes.
When Schwab is unavailable/unconfigured, falls back to delayed indicative ETF proxies strictly
flagged ``indicative=True`` (display-only: ledger hard-blocks new entries on indicative quotes!).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
import time
from typing import Any

from ... import data_source, schwab
from . import base

MONTH_CODES = {1: "F", 2: "G", 3: "H", 4: "J", 5: "K", 6: "M", 7: "N", 8: "Q", 9: "U", 10: "V", 11: "X", 12: "Z"}

FUTURES_CATALOG: tuple[dict[str, Any], ...] = (
    {"symbol": "/MES", "display_name": "Micro E-mini S&P 500", "category": "Equity Index", "tick_size": "0.25", "tick_value": "1.25", "multiplier": "5", "initial_margin": "1550", "maintenance_margin": "1400", "cycle": "quarterly", "proxy_etf": "SPY", "proxy_ratio": 10.0},
    {"symbol": "/MNQ", "display_name": "Micro E-mini Nasdaq-100", "category": "Equity Index", "tick_size": "0.25", "tick_value": "0.50", "multiplier": "2", "initial_margin": "2100", "maintenance_margin": "1900", "cycle": "quarterly", "proxy_etf": "QQQ", "proxy_ratio": 41.0},
    {"symbol": "/MYM", "display_name": "Micro E-mini Dow", "category": "Equity Index", "tick_size": "1", "tick_value": "0.50", "multiplier": "0.5", "initial_margin": "1100", "maintenance_margin": "1000", "cycle": "quarterly", "proxy_etf": "DIA", "proxy_ratio": 100.0},
    {"symbol": "/M2K", "display_name": "Micro E-mini Russell 2000", "category": "Equity Index", "tick_size": "0.1", "tick_value": "0.50", "multiplier": "5", "initial_margin": "950", "maintenance_margin": "850", "cycle": "quarterly", "proxy_etf": "IWM", "proxy_ratio": 10.0},
    {"symbol": "/MGC", "display_name": "Micro Gold (10 oz)", "category": "Metals", "tick_size": "0.10", "tick_value": "1.00", "multiplier": "10", "initial_margin": "1250", "maintenance_margin": "1125", "cycle": "bimonthly_even", "proxy_etf": "GLD", "proxy_ratio": 10.8},
    {"symbol": "/MCL", "display_name": "Micro WTI Crude Oil (100 bbl)", "category": "Energy", "tick_size": "0.01", "tick_value": "1.00", "multiplier": "100", "initial_margin": "850", "maintenance_margin": "770", "cycle": "monthly", "proxy_etf": "USO", "proxy_ratio": 0.95},
    {"symbol": "/ZN", "display_name": "10-Year US Treasury Note", "category": "Rates", "tick_size": "0.015625", "tick_value": "15.625", "multiplier": "1000", "initial_margin": "2200", "maintenance_margin": "2000", "cycle": "quarterly", "proxy_etf": "IEF", "proxy_ratio": 1.15},
    {"symbol": "/6E", "display_name": "Euro FX Futures (125k EUR)", "category": "FX", "tick_size": "0.00005", "tick_value": "6.25", "multiplier": "125000", "initial_margin": "2650", "maintenance_margin": "2400", "cycle": "quarterly", "proxy_etf": None, "proxy_ratio": None},
    {"symbol": "/MBT", "display_name": "Micro Bitcoin (0.1 BTC)", "category": "Crypto", "tick_size": "5", "tick_value": "0.50", "multiplier": "0.1", "initial_margin": "2400", "maintenance_margin": "2150", "cycle": "monthly", "proxy_etf": "IBIT", "proxy_ratio": 1650.0},
)
FUTURES_BY_SYMBOL = {item["symbol"]: item for item in FUTURES_CATALOG}


def _third_friday(year: int, month: int) -> date:
    first = date(year, month, 1)
    offset = (4 - first.weekday()) % 7  # Friday == 4
    return first + timedelta(days=offset + 14)


def front_month_info(root: str, today: date | None = None) -> dict[str, Any]:
    """Compute active front-month CME contract code, expiry date, and days to rollover."""
    today = today or datetime.now(UTC).date()
    spec = FUTURES_BY_SYMBOL.get(root.upper(), {"cycle": "quarterly"})
    cycle = spec["cycle"]
    if cycle == "quarterly":
        months = (3, 6, 9, 12)
    elif cycle == "bimonthly_even":
        months = (2, 4, 6, 8, 10, 12)
    else:
        months = tuple(range(1, 13))
    candidates = []
    for yr in (today.year, today.year + 1):
        for mo in months:
            exp = _third_friday(yr, mo)
            if exp >= today + timedelta(days=2):
                candidates.append((exp, f"{root.upper()}{MONTH_CODES[mo]}{str(yr)[-2:]}"))
    exp_date, code = candidates[0]
    days_left = (exp_date - today).days
    return {
        "front_month": code, "expiry_at": exp_date.isoformat(),
        "days_to_rollover": days_left, "rollover_soon": days_left <= 5,
    }


def catalog(today: date | None = None) -> list[dict[str, Any]]:
    out = []
    for item in FUTURES_CATALOG:
        roll = front_month_info(item["symbol"], today)
        out.append({
            "asset_class": "futures", "symbol": item["symbol"], "display_name": item["display_name"],
            "category": item["category"], "venue": "cme_globex", "quote_currency": "USD",
            "tick_size": item["tick_size"], "tick_value": item["tick_value"], "qty_step": "1",
            "multiplier": item["multiplier"], "initial_margin": item["initial_margin"],
            "maintenance_margin": item["maintenance_margin"], "fee_bps": "0",
            "calendar_id": "us_futures", "expiry_at": roll["expiry_at"], "roll_symbol": roll["front_month"],
            "event_meta": roll,
        })
    return out


async def fetch_quotes(symbols: list[str] | None = None, *, db_path=None) -> list[dict[str, Any]]:
    wanted = [s.upper() for s in (symbols or list(FUTURES_BY_SYMBOL))]
    now_ms = int(time.time() * 1000)
    results: list[dict[str, Any]] = []
    if data_source.schwab_usable() and not base.breaker_open("schwab_futures"):
        try:
            client = schwab.get_client()
            raw = await client.quotes(wanted)
            for sym in wanted:
                q = raw.get(sym)
                if not q:
                    continue
                roll = front_month_info(sym)
                bid, ask, last = q.get("bid"), q.get("ask"), q.get("last")
                mark = (bid + ask) / 2.0 if (bid and ask) else last
                q_ms = int(q["quote_time_ms"]) if q.get("quote_time_ms") else 0
                indicative = q_ms <= 0 or bid is None or ask is None or ask < bid
                results.append({
                    "asset_class": "futures", "symbol": sym, "bid": bid, "ask": ask,
                    "bid_size": q.get("bid_size"), "ask_size": q.get("ask_size"),
                    "last": last, "mark": mark,
                    "quote_time_ms": q_ms, "recv_ts_ms": now_ms,
                    "source": "schwab", "delayed": bool(q.get("delayed")), "indicative": indicative,
                    "extra": roll,
                })
            if results:
                base.note_ok("schwab_futures", mode="schwab", detail=f"Schwab CME L1 ({len(results)} contracts)")
                return results
        except Exception as exc:
            base.note_error("schwab_futures", f"Schwab futures quote error: {type(exc).__name__}", mode="schwab")

    # Display-only indicative fallback from cached ETF proxies (strictly indicative=True -> blocks entries!).
    if db_path is not None:
        from contextlib import closing
        import sqlite3
        from pathlib import Path
        try:
            with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                for sym in wanted:
                    spec = FUTURES_BY_SYMBOL.get(sym)
                    if not spec or not spec.get("proxy_etf") or not spec.get("proxy_ratio"):
                        continue
                    row = conn.execute(
                        "SELECT close, ts_ms FROM history_bars WHERE symbol=? AND interval='1d' ORDER BY ts_ms DESC LIMIT 1",
                        (spec["proxy_etf"],),
                    ).fetchone()
                    if not row or not row["close"]:
                        continue
                    px = round(float(row["close"]) * float(spec["proxy_ratio"]), 4)
                    roll = front_month_info(sym)
                    results.append({
                        "asset_class": "futures", "symbol": sym, "bid": px, "ask": px,
                        "bid_size": None, "ask_size": None, "last": px, "mark": px,
                        "quote_time_ms": int(row["ts_ms"]), "recv_ts_ms": now_ms,
                        "source": f"etf_proxy:{spec['proxy_etf']}", "delayed": True, "indicative": True,
                        "extra": roll,
                    })
            if results:
                base.note_ok("schwab_futures", mode="public", detail=f"Indicative ETF proxy display ({len(results)})")
        except Exception:
            pass
    return results
