"""Curated automation stock universe, presets, and deterministic priority/focus ordering.

Single source of truth shared across automation start/settings validation, Tier-2 strategy selection,
deterministic instrument ranking, and the Automation Desk UniversePicker UI (via GET /api/automation/options).

Priority invariant (owner decision 2026-12-21):
1. Tickers with an open / active position ALWAYS receive strictly highest priority (Tier 0), above all flat
   candidates, so exits, stops, and position management never wait behind new-entry evaluation.
2. Among flat tickers, owner-configured ``high`` focus comes first (Tier 1), then ``normal`` (Tier 2), then ``low``
   (Tier 3). Every curated ticker defaults to ``normal``. Ties follow the input order.
3. Focus weights guide attention, tie-breaking, ranking order, and slot priority; they NEVER loosen or bypass
   Tier-1 deterministic safety gates (liquidity, spread, freshness, overlap, risk caps, or 0DTE/expiry cutoffs).
"""

from __future__ import annotations

import re
from typing import Any

TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.-]{0,15}$")
MAX_RUN_SYMBOLS = 45

FOCUS_LEVELS = ("high", "normal", "low")
FOCUS_RANK = {"high": 0, "normal": 1, "low": 2}
# Bounded deterministic score modifier on a 0..100 composite scale (never overrides hard disqualifiers).
FOCUS_SCORE_DELTA = {"high": 12.0, "normal": 0.0, "low": -10.0}

PRESETS = ("curated", "multi_sleeve", "spy_qqq", "custom")

# The 37 curated instruments occupy distinct canonical overlap groups.
CURATED_GROUPS: tuple[dict[str, Any], ...] = (
    {
        "id": "broad_market",
        "label": "Broad Market",
        "badge": None,
        "description": "Core US index ETFs with deep liquidity and tight option spreads.",
        "default_focus": "normal",
        "tickers": (
            {"symbol": "SPY", "name": "SPDR S&P 500 ETF"},
            {"symbol": "QQQ", "name": "Invesco QQQ Trust"},
            {"symbol": "IWM", "name": "iShares Russell 2000 ETF"},
        ),
    },
    {
        "id": "sector_etfs",
        "label": "Sector ETFs",
        "badge": None,
        "description": "SPDR funds covering all 11 equity sectors.",
        "default_focus": "normal",
        "tickers": (
            {"symbol": "XLK", "name": "Technology Select Sector SPDR"},
            {"symbol": "XLF", "name": "Financial Select Sector SPDR"},
            {"symbol": "XLE", "name": "Energy Select Sector SPDR"},
            {"symbol": "XLV", "name": "Health Care Select Sector SPDR"},
            {"symbol": "XLI", "name": "Industrial Select Sector SPDR"},
            {"symbol": "XLY", "name": "Consumer Discretionary Select Sector SPDR"},
            {"symbol": "XLP", "name": "Consumer Staples Select Sector SPDR"},
            {"symbol": "XLU", "name": "Utilities Select Sector SPDR"},
            {"symbol": "XLB", "name": "Materials Select Sector SPDR"},
            {"symbol": "XLRE", "name": "Real Estate Select Sector SPDR"},
            {"symbol": "XLC", "name": "Communication Services Select Sector SPDR"},
        ),
    },
    {
        "id": "defensive_etfs",
        "label": "Defensive & Cash ETFs",
        "badge": None,
        "description": "Short- and long-duration Treasuries and gold.",
        "default_focus": "normal",
        "tickers": (
            {"symbol": "SGOV", "name": "iShares 0–3 Month Treasury Bond ETF"},
            {"symbol": "SHY", "name": "iShares 1–3 Year Treasury Bond ETF"},
            {"symbol": "TLT", "name": "iShares 20+ Year Treasury Bond ETF"},
            {"symbol": "GLD", "name": "SPDR Gold Trust"},
        ),
    },
    {
        "id": "mag7",
        "label": "Mag 7",
        "badge": None,
        "description": "Mega-cap technology and growth leaders.",
        "default_focus": "normal",
        "tickers": (
            {"symbol": "AAPL", "name": "Apple"},
            {"symbol": "MSFT", "name": "Microsoft"},
            {"symbol": "NVDA", "name": "NVIDIA"},
            {"symbol": "AMZN", "name": "Amazon"},
            {"symbol": "GOOGL", "name": "Alphabet"},
            {"symbol": "META", "name": "Meta Platforms"},
            {"symbol": "TSLA", "name": "Tesla"},
        ),
    },
    {
        "id": "high_liquidity",
        "label": "High-Liquidity Leaders",
        "badge": None,
        "description": "Liquid leaders across technology, communication services, finance, energy, and healthcare.",
        "default_focus": "normal",
        "tickers": (
            {"symbol": "AMD", "name": "AMD"},
            {"symbol": "AVGO", "name": "Broadcom"},
            {"symbol": "NFLX", "name": "Netflix"},
            {"symbol": "JPM", "name": "JPMorgan Chase"},
            {"symbol": "XOM", "name": "Exxon Mobil"},
            {"symbol": "LLY", "name": "Eli Lilly"},
            {"symbol": "PLTR", "name": "Palantir"},
        ),
    },
    {
        "id": "precious_metals",
        "label": "Metals & Miners",
        "badge": None,
        "description": "Silver, miners, and precious metal royalties.",
        "default_focus": "normal",
        "tickers": (
            {"symbol": "SLV", "name": "iShares Silver Trust"},
            {"symbol": "GDX", "name": "VanEck Gold Miners ETF"},
            {"symbol": "NEM", "name": "Newmont"},
            {"symbol": "WPM", "name": "Wheaton Precious Metals"},
            {"symbol": "AEM", "name": "Agnico Eagle Mines"},
        ),
    },
)

CURATED_SYMBOLS: tuple[str, ...] = tuple(
    item["symbol"] for group in CURATED_GROUPS for item in group["tickers"]
)
SPY_QQQ_SYMBOLS: tuple[str, ...] = ("SPY", "QQQ")
MULTI_SLEEVE_SYMBOLS = CURATED_SYMBOLS
SECTOR_ETFS = tuple(item["symbol"] for item in CURATED_GROUPS[1]["tickers"])
DEFENSIVE_ETFS = tuple(item["symbol"] for item in CURATED_GROUPS[2]["tickers"])
ETF_SYMBOLS = frozenset(
    ("SPY", "QQQ", "IWM", "SLV", "GDX", *SECTOR_ETFS, *DEFENSIVE_ETFS)
)
PRECIOUS_METALS_SYMBOLS = frozenset(
    ("GLD", *(item["symbol"] for item in CURATED_GROUPS[-1]["tickers"]))
)
SECTOR_BY_SYMBOL = {
    "AAPL": "XLK", "MSFT": "XLK", "NVDA": "XLK", "AMZN": "XLY",
    "GOOGL": "XLC", "META": "XLC", "TSLA": "XLY", "AMD": "XLK",
    "AVGO": "XLK", "NFLX": "XLC", "JPM": "XLF", "XOM": "XLE",
    "LLY": "XLV", "PLTR": "XLK", "NEM": "XLB", "WPM": "XLB", "AEM": "XLB",
}

_SYMBOL_META: dict[str, dict[str, Any]] = {
    item["symbol"]: {
        "symbol": item["symbol"],
        "name": item["name"],
        "category": group["id"],
        "category_label": group["label"],
        "default_focus": group["default_focus"],
    }
    for group in CURATED_GROUPS for item in group["tickers"]
}


def is_etf(symbol: str) -> bool:
    return str(symbol or "").strip().upper() in ETF_SYMBOLS


def normalize_ticker(value: Any) -> str:
    text = str(value or "").strip().upper()
    if not TICKER_RE.fullmatch(text):
        raise ValueError(f"Invalid ticker symbol: {value!r}.")
    return text


def normalize_focus(value: Any, *, default: str = "normal") -> str:
    if value is None:
        return default
    text = str(value).strip().lower()
    if text not in FOCUS_LEVELS:
        raise ValueError(f"Focus must be one of {', '.join(FOCUS_LEVELS)}.")
    return text


def default_focus_for(symbol: str) -> str:
    meta = _SYMBOL_META.get(str(symbol or "").upper())
    return meta["default_focus"] if meta else "normal"


def category_for(symbol: str) -> str:
    symbol = str(symbol or "").upper()
    if symbol in PRECIOUS_METALS_SYMBOLS:
        # GLD appears with the defensive ETFs in the picker. Preserve the
        # metals fallback cluster when pairwise return history is too thin.
        return "precious_metals"
    meta = _SYMBOL_META.get(symbol)
    return meta["category"] if meta else "custom"


def default_focus_map(symbols: list[str] | tuple[str, ...] = CURATED_SYMBOLS) -> dict[str, str]:
    return {str(sym).upper(): default_focus_for(sym) for sym in symbols}


def prioritize_symbols(
    symbols: list[str] | tuple[str, ...],
    *,
    held_symbols: set[str] | list[str] | tuple[str, ...] = (),
    focus_map: dict[str, str] | None = None,
) -> list[str]:
    """Deterministically order symbols so open positions ALWAYS go first, followed by High -> Normal -> Low focus.

    Symbols within a priority tier retain their original order.
    """
    held = {str(s).upper() for s in (held_symbols or ()) if s}
    focus_lookup = {str(k).upper(): normalize_focus(v) for k, v in (focus_map or {}).items()}
    seen: list[str] = []
    seen_set: set[str] = set()
    for raw in symbols or ():
        sym = str(raw).upper()
        if sym and sym not in seen_set:
            seen_set.add(sym)
            seen.append(sym)
    def sort_key(sym: str):
        in_pos = 0 if sym in held else 1
        focus = focus_lookup.get(sym, default_focus_for(sym))
        return in_pos, FOCUS_RANK[focus]

    return sorted(seen, key=sort_key)


def _clean_symbol_list(values: Any, *, field_name: str) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, (list, tuple, set)):
        raise ValueError(f"{field_name} must be a list of ticker symbols.")
    out: list[str] = []
    seen: set[str] = set()
    for item in values:
        sym = normalize_ticker(item)
        if sym not in seen:
            seen.add(sym)
            out.append(sym)
    return out


def resolve_universe(
    config: dict[str, Any] | None = None,
    *,
    fallback_symbols: list[str] | tuple[str, ...] | None = None,
    held_symbols: set[str] | list[str] | tuple[str, ...] = (),
    max_symbols: int = MAX_RUN_SYMBOLS,
) -> dict[str, Any]:
    """Validate and resolve a universe configuration into canonical symbols, focus weights, and metadata.

    Supported shapes:
      - ``config=None`` + ``fallback_symbols`` -> legacy custom list (preserves backward compatibility).
      - ``config={"preset": "curated", "excluded": [...], "included": [...], "focus": {...}}``
      - ``config={"preset": "spy_qqq", "excluded": [...], "included": [...], "focus": {...}}``
      - ``config={"preset": "custom", "included": [...], "focus": {...}}``
    """
    if config is None:
        if fallback_symbols:
            raw_syms = _clean_symbol_list(list(fallback_symbols), field_name="symbols")
            focus_map = {sym: default_focus_for(sym) for sym in raw_syms}
            return _pack_resolved(
                preset="custom",
                symbols=raw_syms,
                excluded=[],
                included=raw_syms,
                focus_map=focus_map,
                max_symbols=max_symbols,
                preserve_order=True,
                held_symbols=held_symbols,
            )
        config = {"preset": "curated"}

    if not isinstance(config, dict):
        raise ValueError("Universe configuration must be an object.")
    preset = str(config.get("preset") or "curated").strip().lower()
    if preset not in PRESETS:
        raise ValueError(f"Universe preset must be one of {', '.join(PRESETS)}.")

    excluded = _clean_symbol_list(config.get("excluded"), field_name="excluded")
    included = _clean_symbol_list(config.get("included"), field_name="included")
    excluded_set = set(excluded)

    raw_focus = config.get("focus") or {}
    if not isinstance(raw_focus, dict):
        raise ValueError("Universe focus must be a mapping of ticker to focus level.")
    explicit_focus: dict[str, str] = {}
    for key, val in raw_focus.items():
        sym = normalize_ticker(key)
        explicit_focus[sym] = normalize_focus(val)

    if preset == "curated":
        base = list(CURATED_SYMBOLS)
    elif preset == "multi_sleeve":
        base = list(MULTI_SLEEVE_SYMBOLS)
    elif preset == "spy_qqq":
        base = list(SPY_QQQ_SYMBOLS)
    else:
        base = list(included or (fallback_symbols or ()))

    # Exclusions remove symbols from base; explicit custom inclusions (not in base and not excluded) are appended.
    active: list[str] = [sym for sym in base if sym not in excluded_set]
    active_set = set(active)
    clean_included: list[str] = []
    for sym in included:
        if sym in excluded_set:
            continue
        if sym not in active_set:
            active.append(sym)
            active_set.add(sym)
        if preset != "custom" and sym not in base:
            clean_included.append(sym)
        elif preset == "custom":
            clean_included.append(sym)

    if not active:
        raise ValueError("Select at least one active ticker in the universe.")

    focus_map = {
        sym: explicit_focus.get(sym, default_focus_for(sym))
        for sym in active
    }
    ordered = prioritize_symbols(active, held_symbols=held_symbols, focus_map=focus_map)
    return _pack_resolved(
        preset=preset,
        symbols=ordered,
        excluded=[sym for sym in excluded if sym in base],
        included=clean_included,
        focus_map=focus_map,
        max_symbols=max_symbols,
        preserve_order=False,
        held_symbols=held_symbols,
    )


def _pack_resolved(
    *,
    preset: str,
    symbols: list[str],
    excluded: list[str],
    included: list[str],
    focus_map: dict[str, str],
    max_symbols: int,
    preserve_order: bool,
    held_symbols: set[str] | list[str] | tuple[str, ...],
) -> dict[str, Any]:
    if not symbols:
        raise ValueError("Select at least one active ticker.")
    if len(symbols) > max_symbols:
        raise ValueError(f"At most {max_symbols} active tickers per automation run.")
    final_symbols = list(symbols) if preserve_order else prioritize_symbols(
        symbols, held_symbols=held_symbols, focus_map=focus_map
    )
    categories = {sym: category_for(sym) for sym in final_symbols}
    counts = {level: sum(1 for sym in final_symbols if focus_map.get(sym, "normal") == level) for level in FOCUS_LEVELS}
    return {
        "preset": preset,
        "symbols": final_symbols,
        "excluded": list(excluded),
        "included": list(included),
        "focus": {sym: focus_map.get(sym, default_focus_for(sym)) for sym in final_symbols},
        "categories": categories,
        "summary": {
            "active": len(final_symbols),
            "excluded": len(excluded),
            "high": counts["high"],
            "normal": counts["normal"],
            "low": counts["low"],
        },
    }


def catalog_payload() -> dict[str, Any]:
    """Serializable catalog for GET /api/automation/options so UI and backend stay synchronized."""
    return {
        "default_preset": "curated",
        "max_symbols": MAX_RUN_SYMBOLS,
        "focus_levels": [
            {"id": "high", "label": "High", "delta": FOCUS_SCORE_DELTA["high"],
             "description": "Prioritized higher in ranking, AI review order, and open-slot allocation."},
            {"id": "normal", "label": "Normal", "delta": FOCUS_SCORE_DELTA["normal"],
             "description": "Standard weighting based on liquidity, spread, and signal quality."},
            {"id": "low", "label": "Low", "delta": FOCUS_SCORE_DELTA["low"],
             "description": "Deprioritized behind higher-focus setups while remaining eligible."},
        ],
        "presets": [
            {"id": "curated", "label": "Curated Universe",
             "description": "37 liquid stocks and ETFs.",
             "symbols": list(CURATED_SYMBOLS)},
            {"id": "multi_sleeve", "label": "Multi-Sleeve",
             "description": "Broad market, sector and defensive ETFs, and liquid equities.",
             "symbols": list(MULTI_SLEEVE_SYMBOLS)},
            {"id": "spy_qqq", "label": "SPY & QQQ Only",
             "description": "Focus strictly on the two core US market benchmarks.",
             "symbols": list(SPY_QQQ_SYMBOLS)},
        ],
        "groups": [
            {
                "id": group["id"],
                "label": group["label"],
                "badge": group["badge"],
                "description": group["description"],
                "default_focus": group["default_focus"],
                "tickers": [dict(item) for item in group["tickers"]],
            }
            for group in CURATED_GROUPS
        ],
        "default_symbols": list(CURATED_SYMBOLS),
        "default_focus": default_focus_map(CURATED_SYMBOLS),
    }
