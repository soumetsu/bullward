"""Canonical multi-asset types, symbol validators, and instrument metadata (Prompt 100)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import re
from typing import Any, Literal

AssetClass = Literal["crypto", "events", "futures", "forex", "fixed_income"]
ASSET_CLASSES: tuple[AssetClass, ...] = ("crypto", "events", "futures", "forex", "fixed_income")
ACCOUNT_KINDS = ("local_paper", "sandbox_linked")

ASSET_CLASS_META: dict[str, dict[str, Any]] = {
    "crypto": {
        "id": "crypto",
        "label": "Crypto (Spot)",
        "short_label": "Crypto",
        "icon": "₿",
        "calendar_id": "24/7",
        "supports_short": False,
        "supports_fractional": True,
        "margined": False,
        "binary": False,
        "default_cash": "25000",
        "default_leverage": "1",
        "default_interval": "15m",
        "summary": "24/7 spot cryptocurrency pairs with fractional sizing, maker/taker fees, and volatility-targeted automation.",
    },
    "events": {
        "id": "events",
        "label": "Events (Prediction Markets)",
        "short_label": "Events",
        "icon": "◎",
        "calendar_id": "24/7",
        "supports_short": False,
        "supports_fractional": False,
        "margined": False,
        "binary": True,
        "default_cash": "10000",
        "default_leverage": "1",
        "default_interval": "1h",
        "summary": "Binary YES/NO event contracts ($0.01–$0.99 settling to $1.00 or $0.00) from Kalshi and Polymarket.",
    },
    "futures": {
        "id": "futures",
        "label": "Futures (CME Micro & E-Mini)",
        "short_label": "Futures",
        "icon": "⟠",
        "calendar_id": "us_futures",
        "supports_short": True,
        "supports_fractional": False,
        "margined": True,
        "binary": False,
        "default_cash": "25000",
        "default_leverage": "10",
        "default_interval": "15m",
        "summary": "~23/5 CME Globex contracts with native long/short, multipliers, tick values, initial/maintenance margin, and rollover tracking.",
    },
    "forex": {
        "id": "forex",
        "label": "Forex (Spot FX)",
        "short_label": "Forex",
        "icon": "¤",
        "calendar_id": "24/5",
        "supports_short": True,
        "supports_fractional": True,
        "margined": True,
        "binary": False,
        "default_cash": "25000",
        "default_leverage": "20",
        "default_interval": "15m",
        "summary": "24/5 major currency pairs with pip & lot calculators, global session overlap badges, and central-bank carry differentials.",
    },
    "fixed_income": {
        "id": "fixed_income",
        "label": "Fixed Income & Commodities",
        "short_label": "Fixed Income",
        "icon": "⚖",
        "calendar_id": "XNAS",
        "supports_short": False,
        "supports_fractional": True,
        "margined": False,
        "binary": False,
        "default_cash": "50000",
        "default_leverage": "1",
        "default_interval": "1d",
        "summary": "US Treasury yield curve (1M–30Y), duration ladder bond ETFs, and spot metals/energy commodities.",
    },
}

_PATTERNS = {
    "crypto": re.compile(r"^[A-Z0-9]{2,10}-[A-Z]{3,5}$"),
    "events": re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-/]{1,95}$"),
    "futures": re.compile(r"^/[A-Z0-9]{2,8}$"),
    "forex": re.compile(r"^[A-Z]{3}/[A-Z]{3}$"),
    "fixed_income": re.compile(r"^[A-Z0-9][A-Z0-9./\-]{0,15}$"),
}


def validate_asset_class(asset_class: str) -> AssetClass:
    key = str(asset_class or "").strip().lower()
    if key not in ASSET_CLASSES:
        raise ValueError(f"Unsupported asset class '{asset_class}'. Use one of {', '.join(ASSET_CLASSES)}.")
    return key  # type: ignore[return-value]


def normalize_symbol(asset_class: str, raw: str) -> str:
    ac = validate_asset_class(asset_class)
    text = str(raw or "").strip()
    if ac != "events":
        text = text.upper()
    if not _PATTERNS[ac].fullmatch(text):
        raise ValueError(f"Invalid {ac} symbol '{raw}'.")
    return text


@dataclass(frozen=True)
class InstrumentSpec:
    asset_class: str
    symbol: str
    display_name: str
    venue: str
    quote_currency: str = "USD"
    base_currency: str = ""
    tick_size: str = "0.01"
    qty_step: str = "1"
    multiplier: str = "1"
    initial_margin: str = "0"
    maintenance_margin: str = "0"
    fee_bps: str = "0"
    calendar_id: str = "24/7"
    expiry_at: str | None = None
    roll_symbol: str | None = None
    event_meta: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class L1Quote:
    asset_class: str
    symbol: str
    bid: float | None
    ask: float | None
    bid_size: float | None
    ask_size: float | None
    last: float | None
    mark: float | None
    quote_time_ms: int
    recv_ts_ms: int
    source: str
    delayed: bool = False
    indicative: bool = False
    extra: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
