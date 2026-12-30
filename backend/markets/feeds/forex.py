"""Forex (Spot FX) 24/5 market data feed and USD conversion math (Prompt 100).

Priority:
1. Optional `OANDA_PRACTICE_API_KEY` + `OANDA_PRACTICE_ACCOUNT_ID` (live L1 bid/ask + 24/5 OHLC candles).
2. Existing Schwab Market Data (`/marketdata/v1/quotes` for FX pairs).
3. Zero-key ECB/Frankfurter daily reference rates fallback (strictly marked `indicative=True`, display-only!).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
import time
from typing import Any, Callable

from ... import data_source, schwab
from ...settings import setting
from . import base

OANDA_PRACTICE_BASE = "https://api-fxpractice.oanda.com/v3"
FRANKFURTER_BASE = "https://api.frankfurter.app"
D = Decimal

FOREX_CATALOG: tuple[dict[str, Any], ...] = (
    {"symbol": "EUR/USD", "display_name": "Euro / US Dollar", "base": "EUR", "quote": "USD", "oanda": "EUR_USD", "pip": "0.0001", "base_rate_series": "ECBDFR", "quote_rate_series": "DFF"},
    {"symbol": "USD/JPY", "display_name": "US Dollar / Japanese Yen", "base": "USD", "quote": "JPY", "oanda": "USD_JPY", "pip": "0.01", "base_rate_series": "DFF", "quote_rate_series": "IRSTCI01JPM156N"},
    {"symbol": "GBP/USD", "display_name": "British Pound / US Dollar", "base": "GBP", "quote": "USD", "oanda": "GBP_USD", "pip": "0.0001", "base_rate_series": "IUDSOIA", "quote_rate_series": "DFF"},
    {"symbol": "USD/CHF", "display_name": "US Dollar / Swiss Franc", "base": "USD", "quote": "CHF", "oanda": "USD_CHF", "pip": "0.0001", "base_rate_series": "DFF", "quote_rate_series": "IRSTCI01CHM156N"},
    {"symbol": "AUD/USD", "display_name": "Australian Dollar / US Dollar", "base": "AUD", "quote": "USD", "oanda": "AUD_USD", "pip": "0.0001", "base_rate_series": "IRSTCI01AUM156N", "quote_rate_series": "DFF"},
    {"symbol": "USD/CAD", "display_name": "US Dollar / Canadian Dollar", "base": "USD", "quote": "CAD", "oanda": "USD_CAD", "pip": "0.0001", "base_rate_series": "DFF", "quote_rate_series": "IRSTCI01CAM156N"},
    {"symbol": "EUR/GBP", "display_name": "Euro / British Pound", "base": "EUR", "quote": "GBP", "oanda": "EUR_GBP", "pip": "0.0001", "base_rate_series": "ECBDFR", "quote_rate_series": "IUDSOIA"},
)
FOREX_BY_SYMBOL = {item["symbol"]: item for item in FOREX_CATALOG}
_OANDA_GRAN = {"1m": "M1", "5m": "M5", "15m": "M15", "1h": "H1", "1d": "D"}


def catalog() -> list[dict[str, Any]]:
    return [
        {
            "asset_class": "forex", "symbol": item["symbol"], "display_name": item["display_name"],
            "venue": "oanda" if setting("OANDA_PRACTICE_API_KEY") else "fx_interbank",
            "quote_currency": item["quote"], "base_currency": item["base"],
            "tick_size": item["pip"], "qty_step": "1000",  # micro-lot = 1,000 units
            "multiplier": "1", "initial_margin": "0", "maintenance_margin": "0",
            "fee_bps": "0", "calendar_id": "24/5",
        }
        for item in FOREX_CATALOG
    ]


def _parse_pair(symbol: str) -> tuple[str, str]:
    clean = symbol.strip().upper()
    spec = FOREX_BY_SYMBOL.get(clean)
    if spec:
        return spec["base"], spec["quote"]
    if "/" in clean:
        parts = clean.split("/", 1)
        if len(parts[0]) == 3 and len(parts[1]) == 3:
            return parts[0], parts[1]
    raise ValueError(f"Unsupported FX pair '{symbol}'.")


def _currency_to_usd_rate(ccy: str, pair_symbol: str, pair_price: Decimal,
                          quote_lookup: Callable[[str], Decimal | None] | None = None) -> Decimal:
    """Return USD per 1 unit of ``ccy`` (fails closed if a cross-pair USD conversion rate is unavailable)."""
    c = ccy.upper()
    if c == "USD":
        return D("1")
    base_c, quote_c = _parse_pair(pair_symbol)
    if pair_price <= D("0"):
        raise ValueError(f"Non-positive FX rate for {pair_symbol}.")
    if c == base_c and quote_c == "USD":
        return pair_price
    if c == quote_c and base_c == "USD":
        return D("1") / pair_price
    if quote_lookup is not None:
        direct = quote_lookup(f"{c}/USD")
        if direct is not None and direct > D("0"):
            return direct
        inv = quote_lookup(f"USD/{c}")
        if inv is not None and inv > D("0"):
            return D("1") / inv
    raise ValueError(f"Fresh USD conversion quote required for {c} ({pair_symbol}).")


def fx_notional_usd(
    symbol: str,
    units: Decimal | float | str,
    price: Decimal | float | str,
    *,
    quote_lookup: Callable[[str], Decimal | None] | None = None,
) -> Decimal:
    """Convert FX base-currency ``units`` into USD notional.

    - USD/JPY 1,000 units -> $1,000 USD (NOT 150,000!).
    - EUR/USD 1,000 units @ 1.10 -> $1,100 USD.
    - EUR/GBP 1,000 units @ 0.85 with GBP/USD @ 1.25 -> 1,000 * 0.85 * 1.25 = $1,062.50 USD.
    """
    u = D(str(units))
    px = D(str(price))
    base_c, quote_c = _parse_pair(symbol)
    if base_c == "USD":
        return u
    if quote_c == "USD":
        return u * px
    # Cross pair: base notional in quote_c is u * px; convert quote_c -> USD.
    q_to_usd = _currency_to_usd_rate(quote_c, symbol, px, quote_lookup=quote_lookup)
    return u * px * q_to_usd


def fx_quote_to_usd(
    symbol: str,
    quote_amount: Decimal | float | str,
    mark_price: Decimal | float | str,
    *,
    quote_lookup: Callable[[str], Decimal | None] | None = None,
) -> Decimal:
    """Convert a quote-currency P&L or pip amount into USD using ``mark_price`` and optional ``quote_lookup``."""
    amt = D(str(quote_amount))
    px = D(str(mark_price))
    _, quote_c = _parse_pair(symbol)
    rate = _currency_to_usd_rate(quote_c, symbol, px, quote_lookup=quote_lookup)
    return amt * rate


def pip_value_usd(
    symbol: str,
    price: float,
    units: float = 1000.0,
    *,
    quote_lookup: Callable[[str], Decimal | None] | None = None,
) -> float | None:
    """Exact USD value of a 1-pip move for ``units`` of ``symbol`` (returns None if cross USD quote missing)."""
    spec = FOREX_BY_SYMBOL.get(symbol.upper())
    if not spec or price <= 0:
        return None
    pip = D(spec["pip"])
    try:
        usd = fx_quote_to_usd(symbol, pip * D(str(units)), D(str(price)), quote_lookup=quote_lookup)
    except ValueError:
        return None
    return round(float(usd), 4)


def _parse_iso_ms(raw: Any) -> int | None:
    if not raw:
        return None
    try:
        text = str(raw).replace("Z", "+00:00")
        # OANDA timestamps have nanosecond fractions (9 digits); Python fromisoformat accepts up to 6.
        if "." in text:
            head, tail = text.split(".", 1)
            tz_pos = max(tail.find("+"), tail.find("-"))
            frac = tail[:tz_pos] if tz_pos >= 0 else tail
            tz = tail[tz_pos:] if tz_pos >= 0 else ""
            text = f"{head}.{frac[:6]}{tz}"
        return int(datetime.fromisoformat(text).timestamp() * 1000)
    except ValueError:
        return None


async def fetch_quotes(symbols: list[str] | None = None) -> list[dict[str, Any]]:
    wanted = [s.upper() for s in (symbols or list(FOREX_BY_SYMBOL))]
    now_ms = int(time.time() * 1000)
    oanda_key = setting("OANDA_PRACTICE_API_KEY")
    oanda_acc = setting("OANDA_PRACTICE_ACCOUNT_ID")

    # 1. Optional OANDA Practice live L1 feed.
    if oanda_key and oanda_acc and not base.breaker_open("oanda"):
        try:
            instruments = ",".join(FOREX_BY_SYMBOL[s]["oanda"] for s in wanted if s in FOREX_BY_SYMBOL)
            body = await base.get_json(
                f"{OANDA_PRACTICE_BASE}/accounts/{oanda_acc}/pricing",
                params={"instruments": instruments},
                headers={"Authorization": f"Bearer {oanda_key}"},
            )
            by_oanda = {item["oanda"]: item for item in FOREX_CATALOG}
            out = []
            for p in (body or {}).get("prices") or []:
                meta = by_oanda.get(p.get("instrument"))
                if not meta:
                    continue
                bid = float(p["bids"][0]["price"]) if p.get("bids") else None
                ask = float(p["asks"][0]["price"]) if p.get("asks") else None
                mark = (bid + ask) / 2.0 if (bid and ask) else None
                pip = float(meta["pip"])
                spread_pips = round((ask - bid) / pip, 2) if (bid and ask) else None
                q_ms = _parse_iso_ms(p.get("time"))
                tradeable = bool(p.get("tradeable", True)) and str(p.get("status", "tradeable")).lower() == "tradeable"
                indicative = (not tradeable) or (q_ms is None) or (bid is None or ask is None or ask < bid)
                out.append({
                    "asset_class": "forex", "symbol": meta["symbol"], "bid": bid, "ask": ask,
                    "bid_size": None, "ask_size": None, "last": mark, "mark": mark,
                    "quote_time_ms": q_ms or 0, "recv_ts_ms": now_ms,
                    "source": "oanda_practice", "delayed": False, "indicative": indicative,
                    "extra": {"spread_pips": spread_pips, "pip_size": pip, "tradeable": tradeable},
                })
            if out:
                qmap = {row["symbol"]: D(str(row["mark"])) for row in out if row.get("mark")}
                for row in out:
                    row["extra"]["pip_value_1k"] = pip_value_usd(row["symbol"], row["mark"] or 1.0, 1000, quote_lookup=qmap.get)
                base.note_ok("oanda", mode="configured", detail=f"OANDA Practice L1 ({len(out)} pairs)")
                return out
        except Exception as exc:
            base.note_error("oanda", f"OANDA pricing error: {type(exc).__name__}", mode="configured")

    # 2. Schwab Market Data FX quotes (when signed in).
    if data_source.schwab_usable() and not base.breaker_open("schwab_forex"):
        try:
            raw = await schwab.get_client().quotes(wanted)
            out = []
            for sym in wanted:
                q = raw.get(sym)
                if not q:
                    continue
                bid, ask, last = q.get("bid"), q.get("ask"), q.get("last")
                mark = (bid + ask) / 2.0 if (bid and ask) else last
                pip = float(FOREX_BY_SYMBOL.get(sym, {"pip": "0.0001"})["pip"])
                q_ms = int(q["quote_time_ms"]) if q.get("quote_time_ms") else 0
                indicative = q_ms <= 0 or bid is None or ask is None or ask < bid
                out.append({
                    "asset_class": "forex", "symbol": sym, "bid": bid, "ask": ask,
                    "bid_size": q.get("bid_size"), "ask_size": q.get("ask_size"), "last": last, "mark": mark,
                    "quote_time_ms": q_ms, "recv_ts_ms": now_ms,
                    "source": "schwab", "delayed": bool(q.get("delayed")), "indicative": indicative,
                    "extra": {"spread_pips": round((ask - bid) / pip, 2) if (bid and ask) else None, "pip_size": pip},
                })
            if out:
                qmap = {row["symbol"]: D(str(row["mark"])) for row in out if row.get("mark")}
                for row in out:
                    row["extra"]["pip_value_1k"] = pip_value_usd(row["symbol"], row["mark"] or 1.0, 1000, quote_lookup=qmap.get)
                base.note_ok("schwab_forex", mode="schwab", detail=f"Schwab FX L1 ({len(out)} pairs)")
                return out
        except Exception as exc:
            base.note_error("schwab_forex", f"Schwab FX error: {type(exc).__name__}", mode="schwab")

    # 3. Zero-key ECB/Frankfurter reference display fallback (strictly indicative=True -> blocks entries!).
    if not base.breaker_open("frankfurter"):
        try:
            body = await base.get_json(f"{FRANKFURTER_BASE}/latest", params={"from": "USD"})
            rates = (body or {}).get("rates") or {}
            rates["USD"] = 1.0
            out = []
            for sym in wanted:
                meta = FOREX_BY_SYMBOL.get(sym)
                if not meta:
                    continue
                r_base = rates.get(meta["base"])
                r_quote = rates.get(meta["quote"])
                if not r_base or not r_quote:
                    continue
                px = round(float(r_quote) / float(r_base), 5 if meta["pip"] == "0.0001" else 3)
                pip = float(meta["pip"])
                out.append({
                    "asset_class": "forex", "symbol": sym, "bid": px, "ask": px,
                    "bid_size": None, "ask_size": None, "last": px, "mark": px,
                    "quote_time_ms": now_ms, "recv_ts_ms": now_ms,
                    "source": "frankfurter_ecb", "delayed": True, "indicative": True,
                    "extra": {"spread_pips": None, "pip_size": pip, "reference_date": body.get("date")},
                })
            if out:
                qmap = {row["symbol"]: D(str(row["mark"])) for row in out if row.get("mark")}
                for row in out:
                    row["extra"]["pip_value_1k"] = pip_value_usd(row["symbol"], row["mark"] or 1.0, 1000, quote_lookup=qmap.get)
                base.note_ok("frankfurter", mode="public", detail="ECB/Frankfurter daily reference (display only)")
                return out
        except Exception as exc:
            base.note_error("frankfurter", f"Frankfurter FX error: {type(exc).__name__}", mode="public")
    return []


async def fetch_bars(symbol: str, interval: str = "1d", limit: int = 120) -> tuple[list[dict[str, Any]], str]:
    sym = symbol.upper()
    meta = FOREX_BY_SYMBOL.get(sym)
    if not meta:
        return [], "unavailable"
    oanda_key = setting("OANDA_PRACTICE_API_KEY")
    if oanda_key and not base.breaker_open("oanda"):
        try:
            body = await base.get_json(
                f"{OANDA_PRACTICE_BASE}/instruments/{meta['oanda']}/candles",
                params={"granularity": _OANDA_GRAN.get(interval, "D"), "count": min(500, limit), "price": "M"},
                headers={"Authorization": f"Bearer {oanda_key}"},
            )
            bars = []
            for c in (body or {}).get("candles") or []:
                mid = c.get("mid") or {}
                ts = str(c.get("time", ""))[:19] + "Z"
                bars.append({
                    "timestamp": ts, "open": float(mid["o"]), "high": float(mid["h"]),
                    "low": float(mid["l"]), "close": float(mid["c"]), "volume": float(c.get("volume") or 0),
                    "ended": bool(c.get("complete", False)),
                })
            if bars:
                return bars, "oanda_practice"
        except Exception as exc:
            base.note_error("oanda", f"OANDA candles error: {type(exc).__name__}", mode="configured")

    # Zero-key daily reference history from Frankfurter (ONLY for interval == "1d", never masquerading as intraday!).
    if interval == "1d" and not base.breaker_open("frankfurter"):
        try:
            end_d = datetime.now(UTC).date()
            start_d = end_d - timedelta(days=min(365, max(30, limit * 2)))
            body = await base.get_json(
                f"{FRANKFURTER_BASE}/{start_d.isoformat()}..{end_d.isoformat()}",
                params={"from": meta["base"], "to": meta["quote"]},
            )
            rates = (body or {}).get("rates") or {}
            bars = []
            for day_str in sorted(rates):
                val = rates[day_str].get(meta["quote"])
                if val:
                    p = float(val)
                    bars.append({"timestamp": f"{day_str}T17:00:00Z", "open": p, "high": p, "low": p, "close": p, "volume": 0, "ended": True})
            if bars:
                return bars[-limit:], "frankfurter_ecb"
        except Exception as exc:
            base.note_error("frankfurter", f"Frankfurter history error: {type(exc).__name__}", mode="public")
    return [], "unavailable"
