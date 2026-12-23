"""Per-symbol backtest cost profiles: half-spread and slippage assumptions, declared before any result.

Why this exists: the cost-aware engine (backend/backtest.py) charged every symbol a flat 1.0 bp half-spread
plus 1.0 bp slippage (with a $0.005 penny-tick floor on the half-spread). That is honest but blunt: the most
liquid US ETFs and mega-caps usually quote one-cent spreads, which at their prices are well under 1 bp per side.
The owner asked for a SLIGHT calibration for high-liquidity tickers while keeping slippage conservative and never
using costs as a knob to make a strategy pass.

Rules that keep calibration honest:
* Costs come from this declared table (``DEFAULT_HALF_SPREAD_BPS``) or from measured quotes
  (scripts/measure_spreads.py -> backend/data/spread_calibration.json), fixed BEFORE a sweep runs. They are
  never fitted to backtest results.
* Every scorecard records the exact profile it used (``CostProfile.to_dict()``: bps values, source, measurement
  time and sample count), and the sweep's config hash includes the cost mode and the resolved per-symbol values,
  so flat and calibrated runs never share a checkpoint.
* ``mode="flat"`` reproduces the earlier 1.0 + 1.0 bp costs exactly for before/after comparisons.
* Slippage stays 1.0 bp for every symbol in every mode (no calibration of slippage). The $0.005 minimum
  half-spread stays the floor, so low-priced fills still pay at least half a cent per side.

Default table reasoning (half-spread per side, in bp of price). A one-cent quoted spread is a half-spread of
$0.005, which is 0.5 bp at $100, 0.25 bp at $200 and under 0.2 bp above $250. These symbols trade in the
hundreds of dollars with one-cent quotes most of the day, so the values below sit roughly two to four times
above the typical one-cent half-spread, leaving room for the wider quotes at the open and close and in fast
markets:
    SPY  0.4 bp   deepest US ETF book.
    QQQ  0.4 bp   same reasoning as SPY.
    AAPL 0.6 bp   mega-cap single stock; single stocks widen more than index ETFs around events.
    MSFT 0.6 bp   same allowance as AAPL.
    NVDA 0.7 bp   very liquid but more volatile and (at a lower share price) a penny is more bp.
    TSLA 1.0 bp   very liquid but volatile with frequent quote gaps: keeps the flat 1.0 bp.
    any other symbol: the flat 1.0 bp.
The $0.005 floor still applies, so a cheaper share never pays less than half a cent per side. The measured
p75 from scripts/measure_spreads.py can confirm or replace these values.

Measured mode: the p75 half-spread (bp) per symbol from the calibration file, used only when the file is fresh
(``MAX_CALIBRATION_AGE_DAYS``, and not dated more than five minutes in the future), the symbol has at least
``MIN_SAMPLES`` quotes, and the value is finite, positive and at least 25% of the table default (so a tampered or
broken file can never push costs toward zero). Otherwise the default table
is used and the profile's ``note`` says why. Nothing here calls the network or a model.
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path

MODES = ("default", "flat", "measured")
SOURCES = ("default", "measured", "flat", "override")
FLAT_HALF_SPREAD_BPS = 1.0
SLIPPAGE_BPS = 1.0
MIN_HALF_SPREAD = 0.005          # dollars: the penny-tick floor (half of one cent)
DEFAULT_HALF_SPREAD_BPS = {"SPY": 0.4, "QQQ": 0.4, "AAPL": 0.6, "MSFT": 0.6, "NVDA": 0.7, "TSLA": 1.0}
MAX_CALIBRATION_AGE_DAYS = 30
MIN_SAMPLES = 30
MAX_FUTURE_SKEW = timedelta(minutes=5)   # a measured_at further in the future than this is rejected
MEASURED_FLOOR_FRACTION = 0.25           # a measured half-spread below 25% of the table default is invalid
COST_FIELDS = ("half_spread_bps", "slippage_bps", "min_half_spread")
CALIBRATION_PATH = Path(__file__).resolve().parent / "data" / "spread_calibration.json"


@dataclass(frozen=True)
class CostProfile:
    symbol: str
    half_spread_bps: float
    slippage_bps: float = SLIPPAGE_BPS
    min_half_spread: float = MIN_HALF_SPREAD
    source: str = "default"            # default | measured | flat | override
    measured_at: str | None = None
    sample_count: int | None = None
    note: str = ""

    def request_fields(self) -> dict:
        """The BacktestRequest cost fields this profile sets."""
        return {"half_spread_bps": self.half_spread_bps, "slippage_bps": self.slippage_bps,
                "min_half_spread": self.min_half_spread}

    def to_dict(self) -> dict:
        return asdict(self)

    def label(self) -> str:
        where = {"default": "default table", "measured": "measured", "flat": "flat", "override": "override"}
        return (f"{self.symbol} half-spread {self.half_spread_bps:g} bp + slippage {self.slippage_bps:g} bp "
                f"({where.get(self.source, self.source)})")


def validate_mode(mode: str) -> str:
    value = str(mode or "").strip().lower()
    if value not in MODES:
        raise ValueError(f"Cost profile must be one of {', '.join(MODES)}.")
    return value


def flat_profile(symbol: str, note: str = "") -> CostProfile:
    return CostProfile(symbol=symbol.strip().upper(), half_spread_bps=FLAT_HALF_SPREAD_BPS,
                       slippage_bps=SLIPPAGE_BPS, min_half_spread=MIN_HALF_SPREAD, source="flat", note=note)


def default_profile(symbol: str, note: str = "") -> CostProfile:
    symbol = symbol.strip().upper()
    if symbol in DEFAULT_HALF_SPREAD_BPS:
        return CostProfile(symbol=symbol, half_spread_bps=DEFAULT_HALF_SPREAD_BPS[symbol], source="default",
                           note=note)
    extra = "Not in the calibrated table; the flat 1.0 bp half-spread applies."
    return CostProfile(symbol=symbol, half_spread_bps=FLAT_HALF_SPREAD_BPS, source="default",
                       note=f"{note} {extra}".strip())


def _parse_time(text) -> datetime | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def load_calibration(path: str | Path | None = None) -> dict | None:
    """The measured calibration file, or None when it is missing or unreadable (never raises)."""
    path = Path(path) if path else CALIBRATION_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("symbols"), dict) else None


def calibration_status(calibration: dict | None, now: datetime | None = None) -> tuple[bool, str]:
    """(usable, reason). Usable means present, sampled in regular hours only, not dated more than
    MAX_FUTURE_SKEW in the future (a future date would never expire) and no older than MAX_CALIBRATION_AGE_DAYS."""
    if calibration is None:
        return False, "No measured spread calibration file; using the default table."
    if not isinstance(calibration, dict) or not isinstance(calibration.get("symbols"), dict):
        return False, "The spread calibration file is malformed; using the default table."
    if calibration.get("regular_hours_only") is not True:
        return False, ("The spread calibration was not sampled inside regular hours only (plumbing test); using the "
                       "default table.")
    measured = _parse_time(calibration.get("measured_at"))
    if measured is None:
        return False, "The spread calibration file has no readable measured_at; using the default table."
    age = (now or datetime.now(UTC)) - measured
    if age < -MAX_FUTURE_SKEW:
        return False, "The spread calibration is dated in the future; using the default table."
    if age > timedelta(days=MAX_CALIBRATION_AGE_DAYS):
        return False, (f"The spread calibration is {age.days} days old (limit {MAX_CALIBRATION_AGE_DAYS}); "
                       "using the default table.")
    return True, ""


def measured_profile(symbol: str, calibration: dict | None, now: datetime | None = None) -> CostProfile:
    symbol = symbol.strip().upper()
    usable, reason = calibration_status(calibration, now)
    if not usable:
        return default_profile(symbol, reason)
    entry = calibration["symbols"].get(symbol)
    if not isinstance(entry, dict):
        return default_profile(symbol, f"{symbol} was not measured; using the default table.")
    value, count = entry.get("half_spread_bps_p75"), entry.get("samples")
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0
            or value > 500):
        return default_profile(symbol, f"{symbol} has no valid measured p75 half-spread; using the default table.")
    table = default_profile(symbol).half_spread_bps
    floor = table * MEASURED_FLOOR_FRACTION
    if value < floor:
        # A calibration must never silently make costs near zero.
        return default_profile(symbol, f"{symbol} measured p75 half-spread {value:g} bp is below the sanity floor "
                                       f"({floor:g} bp, {MEASURED_FLOOR_FRACTION:.0%} of the {table:g} bp table "
                                       "value); using the default table.")
    if isinstance(count, bool) or not isinstance(count, int) or count < MIN_SAMPLES:
        return default_profile(symbol, f"{symbol} has fewer than {MIN_SAMPLES} measured quotes; using the default "
                                       "table.")
    return CostProfile(symbol=symbol, half_spread_bps=round(float(value), 4), source="measured",
                       measured_at=calibration.get("measured_at"), sample_count=count,
                       note="p75 of measured regular-session half-spreads.")


def profile_for(symbol: str, mode: str = "default", *, calibration: dict | None = None,
                calibration_path: str | Path | None = None, now: datetime | None = None) -> CostProfile:
    """The cost profile for ``symbol`` under ``mode`` (default | flat | measured).

    measured reads ``calibration`` (or the file at ``calibration_path`` / CALIBRATION_PATH) and falls back to
    the default table, with a note, when it is missing, stale or lacks the symbol."""
    mode = validate_mode(mode)
    if mode == "flat":
        return flat_profile(symbol)
    if mode == "default":
        return default_profile(symbol)
    if calibration is None:
        calibration = load_calibration(calibration_path)
    return measured_profile(symbol, calibration, now)


@lru_cache(maxsize=4)
def _calibration_at(path: Path, modified_ns: int) -> dict | None:
    return load_calibration(path)


def fill_friction(symbol: str, price: float, now: datetime | None = None) -> float:
    """Dollars per share one side of a stock market order gives up in the model the sweeps charge: half the measured
    spread (default table when there is no fresh calibration, never below the penny floor) plus slippage."""
    try:
        calibration = _calibration_at(CALIBRATION_PATH, CALIBRATION_PATH.stat().st_mtime_ns)
    except OSError:
        calibration = None
    profile = measured_profile(symbol, calibration, now)
    return max(profile.min_half_spread, price * profile.half_spread_bps / 10_000) + price * profile.slippage_bps / 10_000


def apply_overrides(profile: CostProfile, overrides: dict | None) -> CostProfile:
    """A caller's explicit request overrides win; the recorded profile then says source="override"."""
    current = profile.request_fields()
    changed = {key: float(overrides[key]) for key in COST_FIELDS
               if overrides and overrides.get(key) is not None and float(overrides[key]) != current[key]}
    if not changed:
        return profile        # nothing differs (also makes applying the same overrides twice a no-op)
    values = {**current, **changed}
    return CostProfile(symbol=profile.symbol, source="override", note=f"Caller override of the {profile.source} "
                       "profile.", **values)


def resolve_profiles(symbols, mode: str = "default", *, calibration_path: str | Path | None = None,
                     now: datetime | None = None, overrides: dict | None = None) -> dict[str, CostProfile]:
    """One profile per symbol, reading the calibration file at most once."""
    mode = validate_mode(mode)
    calibration = load_calibration(calibration_path) if mode == "measured" else None
    return {symbol.strip().upper(): apply_overrides(profile_for(symbol, mode, calibration=calibration, now=now),
                                                    overrides)
            for symbol in symbols}
