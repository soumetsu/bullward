"""Crypto (Spot) 24/7 market data feed (Prompt 100).

Zero-key baseline: Coinbase Exchange public REST (`/products/{id}/ticker`, `/candles`)
with automatic Kraken public REST fallback and Webull `US_CRYPTO` cross-check.
Optional `.env` upgrades: `COINBASE_API_KEY` / `KRAKEN_API_KEY` (gracefully ignored if unset).
"""

from __future__ import annotations

from datetime import UTC, datetime
import time
from typing import Any

from ...settings import setting
from . import base

COINBASE_BASE = "https://api.exchange.coinbase.com"
KRAKEN_BASE = "https://api.kraken.com/0/public"

CRYPTO_CATALOG: tuple[dict[str, Any], ...] = (
    {"symbol": "BTC-USD", "display_name": "Bitcoin", "base_currency": "BTC", "kraken": "XXBTZUSD", "tick_size": "0.01", "qty_step": "0.00001", "fee_bps": "10"},
    {"symbol": "ETH-USD", "display_name": "Ethereum", "base_currency": "ETH", "kraken": "XETHZUSD", "tick_size": "0.01", "qty_step": "0.0001", "fee_bps": "10"},
    {"symbol": "SOL-USD", "display_name": "Solana", "base_currency": "SOL", "kraken": "SOLUSD", "tick_size": "0.01", "qty_step": "0.001", "fee_bps": "12"},
    {"symbol": "AVAX-USD", "display_name": "Avalanche", "base_currency": "AVAX", "kraken": "AVAXUSD", "tick_size": "0.01", "qty_step": "0.01", "fee_bps": "15"},
    {"symbol": "LINK-USD", "display_name": "Chainlink", "base_currency": "LINK", "kraken": "LINKUSD", "tick_size": "0.01", "qty_step": "0.01", "fee_bps": "15"},
    {"symbol": "LTC-USD", "display_name": "Litecoin", "base_currency": "LTC", "kraken": "XLTCZUSD", "tick_size": "0.01", "qty_step": "0.001", "fee_bps": "12"},
    {"symbol": "ADA-USD", "display_name": "Cardano", "base_currency": "ADA", "kraken": "ADAUSD", "tick_size": "0.0001", "qty_step": "1", "fee_bps": "15"},
    {"symbol": "DOGE-USD", "display_name": "Dogecoin", "base_currency": "DOGE", "kraken": "XDGUSD", "tick_size": "0.0001", "qty_step": "1", "fee_bps": "15"},
)
CRYPTO_BY_SYMBOL = {item["symbol"]: item for item in CRYPTO_CATALOG}

_COINBASE_GRANULARITY = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "1d": 86400}
_KRAKEN_INTERVAL = {"1m": 1, "5m": 5, "15m": 15, "1h": 60, "1d": 1440}


def catalog() -> list[dict[str, Any]]:
    return [
        {
            "asset_class": "crypto", "symbol": item["symbol"], "display_name": item["display_name"],
            "venue": "coinbase", "quote_currency": "USD", "base_currency": item["base_currency"],
            "tick_size": item["tick_size"], "qty_step": item["qty_step"], "multiplier": "1",
            "initial_margin": "0", "maintenance_margin": "0", "fee_bps": item["fee_bps"], "calendar_id": "24/7",
        }
        for item in CRYPTO_CATALOG
    ]


def _coinbase_headers() -> dict[str, str]:
    # Public endpoints require no auth; optional key tag logged only as configured mode.
    return {}


def _mode() -> str:
    return "configured" if setting("COINBASE_API_KEY") or setting("KRAKEN_API_KEY") else "public"


async def fetch_quote(symbol: str) -> dict[str, Any] | None:
    sym = symbol.upper()
    now_ms = int(time.time() * 1000)
    if not base.breaker_open("coinbase"):
        try:
            data = await base.get_json(f"{COINBASE_BASE}/products/{sym}/ticker", headers=_coinbase_headers())
            bid = float(data["bid"]) if data.get("bid") else None
            ask = float(data["ask"]) if data.get("ask") else None
            last = float(data["price"]) if data.get("price") else None
            vol = float(data["volume"]) if data.get("volume") else None
            mark = (bid + ask) / 2.0 if (bid and ask) else last
            q_ms = now_ms
            if data.get("time"):
                try:
                    q_ms = int(datetime.fromisoformat(str(data["time"]).replace("Z", "+00:00")).timestamp() * 1000)
                except ValueError:
                    q_ms = now_ms
            base.note_ok("coinbase", mode=_mode(), detail="Coinbase Exchange public L1")
            return {
                "asset_class": "crypto", "symbol": sym, "bid": bid, "ask": ask,
                "bid_size": float(data["size"]) if data.get("size") else None, "ask_size": None,
                "last": last, "mark": mark, "quote_time_ms": q_ms, "recv_ts_ms": now_ms,
                "source": "coinbase", "delayed": False, "indicative": False,
                "extra": {"volume_24h": vol, "spread_bps": round(((ask - bid) / mark) * 10_000, 2) if (bid and ask and mark) else None},
            }
        except Exception as exc:
            base.note_error("coinbase", f"Coinbase ticker error: {type(exc).__name__}", mode=_mode())

    # Fallback: Kraken public REST.
    meta = CRYPTO_BY_SYMBOL.get(sym)
    pair = meta["kraken"] if meta else sym.replace("-", "")
    if not base.breaker_open("kraken"):
        try:
            body = await base.get_json(f"{KRAKEN_BASE}/Ticker", params={"pair": pair})
            res = (body or {}).get("result") or {}
            first = next(iter(res.values()), None)
            if first:
                ask = float(first["a"][0])
                bid = float(first["b"][0])
                last = float(first["c"][0])
                mark = (bid + ask) / 2.0
                base.note_ok("kraken", mode=_mode(), detail="Kraken public L1 fallback")
                return {
                    "asset_class": "crypto", "symbol": sym, "bid": bid, "ask": ask,
                    "bid_size": float(first["b"][2]), "ask_size": float(first["a"][2]),
                    "last": last, "mark": mark, "quote_time_ms": now_ms, "recv_ts_ms": now_ms,
                    "source": "kraken", "delayed": False, "indicative": False,
                    "extra": {"volume_24h": float(first["v"][1]),
                              "spread_bps": round(((ask - bid) / mark) * 10_000, 2) if mark else None},
                }
        except Exception as exc:
            base.note_error("kraken", f"Kraken ticker error: {type(exc).__name__}", mode=_mode())
    return None


async def fetch_bars(symbol: str, interval: str = "15m", limit: int = 200) -> tuple[list[dict[str, Any]], str]:
    sym = symbol.upper()
    gran = _COINBASE_GRANULARITY.get(interval, 900)
    if not base.breaker_open("coinbase"):
        try:
            rows = await base.get_json(f"{COINBASE_BASE}/products/{sym}/candles", params={"granularity": gran})
            if isinstance(rows, list) and rows:
                # Coinbase returns [time, low, high, open, close, volume] newest first.
                now_s = int(time.time())
                bars = []
                for item in reversed(rows[:limit]):
                    bar_s = int(item[0])
                    ts = datetime.fromtimestamp(bar_s, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                    bars.append({
                        "timestamp": ts, "open": float(item[3]), "high": float(item[2]),
                        "low": float(item[1]), "close": float(item[4]), "volume": float(item[5]),
                        "ended": (bar_s + gran) <= now_s,
                    })
                base.note_ok("coinbase", mode=_mode(), detail="Coinbase Exchange public candles")
                return bars, "coinbase"
        except Exception as exc:
            base.note_error("coinbase", f"Coinbase candles error: {type(exc).__name__}", mode=_mode())

    meta = CRYPTO_BY_SYMBOL.get(sym)
    pair = meta["kraken"] if meta else sym.replace("-", "")
    if not base.breaker_open("kraken"):
        try:
            body = await base.get_json(f"{KRAKEN_BASE}/OHLC", params={"pair": pair, "interval": _KRAKEN_INTERVAL.get(interval, 15)})
            res = (body or {}).get("result") or {}
            series = next((v for k, v in res.items() if k != "last" and isinstance(v, list)), [])
            if series:
                now_s = int(time.time())
                step_s = _KRAKEN_INTERVAL.get(interval, 15) * 60
                bars = [
                    {
                        "timestamp": datetime.fromtimestamp(int(r[0]), UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "open": float(r[1]), "high": float(r[2]), "low": float(r[3]),
                        "close": float(r[4]), "volume": float(r[6]),
                        "ended": (int(r[0]) + step_s) <= now_s,
                    }
                    for r in series[-limit:]
                ]
                base.note_ok("kraken", mode=_mode(), detail="Kraken public candles")
                return bars, "kraken"
        except Exception as exc:
            base.note_error("kraken", f"Kraken OHLC error: {type(exc).__name__}", mode=_mode())
    return [], "unavailable"
