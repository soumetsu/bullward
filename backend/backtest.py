"""Backtest recorded market data without touching any paper portfolio.

Two layers share one request:

* The receipt-clock audit (top-level ``shares``/``cash``/``signals``/``candles``) replays
  individual observations in receipt order with a frictionless one-share SMA ledger. It is
  kept unchanged so earlier checks and the CLI stay comparable.
* The cost-aware engine (``report``) walks completed regular-session bars, decides on
  each bar close, fills on the next bar's open while crossing the spread, charges
  slippage, commissions and regulatory fees, evaluates intrabar High/Low stops and
  targets, sizes by dollar risk and reports Net P&L, Cost Drag, drawdown and ratios.
  Strategy signals come from the deterministic indicators registry; ``strategy="ai"``
  asks the Tier 2 strategy picker for a plan from pre-start data only, then executes
  the plan with zero model calls inside the bar loop.

Wave 7 additions (all optional; defaults reproduce earlier results exactly):

* ``interval_minutes`` also accepts 30, 60 and 390 (one regular session, the daily bar).
* ``horizon`` ("scalp", "intraday", "swing"; see backend/horizons.py) supplies the default
  execution delay. ``exec_delay_ms`` converts order latency into extra adverse price movement
  on every market fill, estimated from the last completed bar's range (never favorable).
* ``exit_profile`` (a backend/exits.py ExitProfile dict) replaces the ATR stop/target rules.
* ``tax_rate`` adds the flat after-tax figures from backend/tax.py to the report metrics.
* ``plan`` may carry precomputed causal ``votes``/``atrs`` and a ``trade_from`` warmup index so
  walk-forward sweeps reuse indicator series without re-deciding on earlier bars.
"""

import argparse
import asyncio
from contextlib import closing
from datetime import UTC, datetime, time as clock_time, timedelta
from decimal import Decimal
import json
import math
from pathlib import Path
import sqlite3
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, field_validator

from .indicators import SmaPair, Window, evaluate_signal, exit_regimes, list_signals, list_strategies
from .observations import DEFAULT_DB_PATH
from .risk import check_spread, position_size as risk_position_size, reentry_ready, stock_limits_for
from .paper import STARTING_CASH, _price, stamp, trade_balances
from .tax import DEFAULT_TAX_RATE, after_tax, validate_rate
from .timeframes import EASTERN, session_bounds

MINUTE = timedelta(minutes=1)
STRATEGY_PATTERN = r"^[A-Za-z_+ ]{2,64}$"
DAILY_MINUTES = 390  # one regular session; interval_minutes=390 means daily bars
DEFAULT_CASH_ANNUAL_RATE = 0.045
DEFAULT_LTCG_SCENARIO_RATE = 0.15
HORIZON_NAMES = ("scalp", "intraday", "swing")
# Default order latency by horizon (milliseconds). Kept here so backtest.py has no import cycle;
# backend/horizons.py documents and re-exports the same values.
HORIZON_EXEC_DELAY_MS = {"scalp": 2000, "intraday": 1000, "swing": 1000}
# Expected adverse move over a delay d inside a bar of length T, as a fraction of that bar's
# High-Low range: DELAY_RANGE_FRACTION x sqrt(min(1, d / T)) (random-walk scaling).
DELAY_RANGE_FRACTION = 0.5


def periods_per_year(interval_minutes):
    """Bars per year for annualizing Sharpe/Sortino: 252 sessions x bars per session."""
    if interval_minutes >= DAILY_MINUTES:
        return 252
    return 252 * math.ceil(DAILY_MINUTES / interval_minutes)


class BacktestRequest(BaseModel, extra="forbid"):
    symbol: str = Field(min_length=1, max_length=64, pattern=r"^\S+$")
    source: str = Field(min_length=1, max_length=64)
    start: AwareDatetime
    end: AwareDatetime
    short: Window = 2
    long: Window = 3
    through_id: int | None = Field(default=None, ge=1, le=2**63 - 1)
    # Cost-aware engine settings. Every field is optional so earlier callers keep working.
    strategy: str = Field(default="sma", pattern=STRATEGY_PATTERN)
    strategy_settings: dict[str, dict[str, int | float]] | None = None
    bar_source: Literal["auto", "observations", "webull_bars"] = "auto"
    interval_minutes: Literal[1, 5, 15, 30, 60, 390] = 1
    starting_equity: float = Field(default=10_000, gt=0, le=1e9)
    risk_pct: float = Field(default=0.005, gt=0, le=0.05)
    atr_period: int = Field(default=14, ge=2, le=100)
    stop_atr: float = Field(default=1.5, gt=0, le=20)
    target_atr: float = Field(default=3.0, ge=0, le=50)
    max_position_pct: float = Field(default=1.0, gt=0, le=1.0)
    max_hold_bars: int | None = Field(default=None, ge=1, le=100_000)
    allow_short: bool = False
    half_spread_bps: float = Field(default=1.0, ge=0, le=500)
    min_half_spread: float = Field(default=0.005, ge=0, le=100)
    slippage_bps: float = Field(default=1.0, ge=0, le=500)
    commission_per_share: float = Field(default=0.0, ge=0, le=10)
    commission_per_contract: float = Field(default=0.65, ge=0, le=100)
    sec_fee_per_million: float = Field(default=27.8, ge=0, le=1000)
    taf_per_share: float = Field(default=0.000166, ge=0, le=1)
    taf_max: float = Field(default=8.30, ge=0, le=1000)
    multiplier: Literal[1, 100] = 1
    zero_dte: bool = False
    flatten_time: str = Field(default="15:30", pattern=r"^\d{2}:\d{2}$")
    flatten_eod: bool = True
    train_days: int = Field(default=5, ge=1, le=30)
    # Wave 7 (optional, additive). None keeps the earlier behaviour exactly.
    horizon: Literal["scalp", "intraday", "swing"] | None = None
    exec_delay_ms: int | None = Field(default=None, ge=0, le=600_000)
    exit_profile: dict | None = None
    tax_rate: float | None = Field(default=None, ge=0, le=0.8)
    cash_annual_rate: float = Field(default=DEFAULT_CASH_ANNUAL_RATE, ge=0, le=1)
    ltcg_tax_rate: float = Field(default=DEFAULT_LTCG_SCENARIO_RATE, ge=0, le=0.8)

    @field_validator("flatten_time")
    @classmethod
    def _flatten_window(cls, value):
        hour, minute = (int(part) for part in value.split(":"))
        if not (15, 30) <= (hour, minute) <= (15, 45):
            raise ValueError("flatten_time must be between 15:30 and 15:45 ET.")
        return value


def valuation(account, price):
    unrealized = account["shares"] * price - Decimal(account["cost_basis"])
    equity = Decimal(account["cash"]) + account["shares"] * price
    return {**account, "unrealized": str(unrealized), "equity": str(equity)}


def simulate(rows, pair, start):
    account = {"cash": STARTING_CASH, "shares": 0, "cost_basis": "0", "realized": "0"}
    candles, signals = [], []
    # Keep individual quotes only until a minute closes so in-time revisions can replace them.
    open_minutes = {}
    previous_clock = start
    mark = closed_mark = pending = None
    receipt_count = ignored = through_id = 0
    for row_id, source_ms, received, raw_price, revision in rows:
        through_id = max(through_id, row_id)
        receipt_count += 1
        clock = datetime.fromisoformat(received)
        market = datetime.fromtimestamp(source_ms / 1000, UTC)
        minute = market.replace(second=0, microsecond=0)
        bounds = session_bounds(market.astimezone(EASTERN).date())
        price = _price(raw_price)
        valid = (price is not None and start <= market <= clock and bounds
                 and bounds[0] <= market < bounds[1] and previous_clock < minute + MINUTE
                 and clock <= minute + MINUTE)
        if valid and revision is not None:
            for quotes in open_minutes.values():
                quotes.pop(revision, None)
        if valid:
            open_minutes.setdefault(minute, {})[row_id] = (market, receipt_count, price)
        else:
            ignored += 1

        # An order already had to exist before this receipt. A decision below cannot fill here.
        if pending and clock >= pending["expires"]:
            pending.update(status="unfilled", reason="Session ended before a fill.")
            pending = None
        if (pending and valid and clock > pending["submitted"]
                and market >= pending["submitted"] and clock < bounds[1]):
            try:
                account = trade_balances(account, pending["side"], 1, price)
                pending.update(status="filled", fill_price=str(price), filled_at=received,
                               fill_id=row_id, market_time=stamp(market), **valuation(account, price))
            except ValueError as error:
                pending.update(status="rejected", reason=str(error), rejected_at=received)
            pending = None

        for opened in sorted(key for key in open_minutes if key + MINUTE <= clock):
            quotes = open_minutes.pop(opened)
            if not quotes:
                continue
            closed_mark = max(quotes.values())
            close = closed_mark[2]
            short, long, direction = pair.add(close)
            point = {"minute": stamp(opened), "close": str(close), "decided_at": received,
                     "decision_id": row_id, "short": float(short) if short is not None else None,
                     "long": float(long) if long is not None else None, "crossover": direction}
            candles.append(point)
            if not direction:
                continue
            signal = {**point, "status": "skipped"}
            signals.append(signal)
            expires = session_bounds(opened.astimezone(EASTERN).date())[1]
            if clock >= expires:
                signal["reason"] = "Session already ended."
            elif pending:
                signal["reason"] = "An earlier order is pending."
            elif direction == "up" and account["shares"]:
                signal["reason"] = "Already holding one share."
            elif direction == "down" and not account["shares"]:
                signal["reason"] = "No shares to sell."
            else:
                signal.update(side="buy" if direction == "up" else "sell", quantity=1,
                              status="unfilled", submitted=clock,
                              expires=expires)
                pending = signal
        previous_clock = clock

    mark = max((quote for quotes in open_minutes.values() for quote in quotes.values()), default=closed_mark)
    if mark is None:
        raise ValueError("No eligible regular-session prices in this recording and time range.")
    if pending:
        pending["reason"] = "Recording ended before a fill."
    final = valuation(account, mark[2])
    change = Decimal(final["equity"]) - Decimal(STARTING_CASH)
    return {
        "through_id": through_id, "receipts": receipt_count, "ignored": ignored,
        "last_receipt": stamp(previous_clock), "mark": str(mark[2]), "mark_time": stamp(mark[0]),
        "starting_cash": STARTING_CASH, **final, "profit": str(change),
        "return_percent": str(change / Decimal(STARTING_CASH) * 100),
        "orders": sum("side" in s for s in signals),
        "fills": sum(s["status"] == "filled" for s in signals),
        "signals": signals, "candles": candles,
    }


# ---------------------------------------------------------------------------
# Strategy registry adapter. Parameters are clamped to validated bounds before use.

PARAM_BOUNDS = {
    "rsi": {"period": ("int", 2, 50, 14), "bullish": ("float", 50, 90, 55), "bearish": ("float", 10, 50, 45)},
    "ema_cross": {"short": ("int", 2, 50, 9), "long": ("int", 3, 200, 21)},
    "sma_cross": {"short": ("int", 2, 50, 20), "long": ("int", 3, 200, 50)},
    "macd": {"fast": ("int", 2, 50, 12), "slow": ("int", 3, 100, 26), "signal": ("int", 2, 50, 9)},
    "vwap": {"deadband": ("float", 0, 0.01, 0)},
    "orb": {"opening_bars": ("int", 1, 60, 15)},
    "adx": {"period": ("int", 2, 50, 14), "threshold": ("float", 10, 50, 22)},
    "rsi_reversion": {"period": ("int", 2, 10, 2), "oversold": ("float", 1, 40, 10),
                      "overbought": ("float", 60, 99, 90), "trend_sma": ("int", 0, 300, 200)},
    "supertrend": {"period": ("int", 5, 30, 10), "multiplier": ("float", 1.5, 5.0, 3.0)},
    "ema_pullback": {"fast": ("int", 5, 50, 12), "slow": ("int", 20, 200, 30), "rsi_period": ("int", 2, 14, 5)},
    "nr7_breakout": {"window": ("int", 4, 14, 7), "trend_ema": ("int", 10, 200, 30)},
    "rs_leader": {"lookback": ("int", 10, 60, 15), "trend_ema": ("int", 20, 200, 30)},
}
ORDERED_PAIRS = {"rsi": ("bearish", "bullish"), "ema_cross": ("short", "long"),
                 "sma_cross": ("short", "long"), "macd": ("fast", "slow"),
                 "rsi_reversion": ("oversold", "overbought"), "ema_pullback": ("fast", "slow")}
RISK_BOUNDS = {"risk_pct": (0.001, 0.02), "stop_atr": (0.5, 5.0), "target_atr": (0.0, 10.0)}
REGIMES = ("trend", "range")
_ALIASES = {"ema": "ema_cross", "sma": "sma_cross", "emacross": "ema_cross", "smacross": "sma_cross"}


def _component(name):
    key = name.strip().lower().replace("-", "_").replace(" ", "_")
    key = _ALIASES.get(key, key)
    if key not in list_signals():
        raise ValueError(f"Unknown strategy component '{name}'.")
    return key


def strategy_catalog():
    """Strategies the backtest can execute, with component lists and parameter bounds."""
    combined = {item["name"]: item for item in list_strategies()}
    choices = [{"name": "sma", "label": "SMA pair (short/long)", "components": ["sma_cross"], "kind": "legacy"}]
    choices += [{"name": name, "label": name.replace("_", " ").upper(), "components": [name], "kind": "signal"}
                for name in list_signals() if name != "sma_cross"]
    choices += [{"name": name, "label": name, "components": list(spec["components"]), "kind": "combined",
                 "agreement": spec.get("agreement"), "regime_filter": spec.get("regime_filter")}
                for name, spec in combined.items()]
    choices.append({"name": "ai", "label": "AI picks", "components": [], "kind": "ai"})
    bounds = {name: {key: {"type": kind, "min": low, "max": high, "default": default}
                     for key, (kind, low, high, default) in params.items()}
              for name, params in PARAM_BOUNDS.items()}
    return {"strategies": choices, "parameter_bounds": bounds,
            "risk_bounds": {key: {"min": low, "max": high} for key, (low, high) in RISK_BOUNDS.items()}}


def resolve_strategy(name):
    """Return (canonical name, spec) for sma, single signals, registry combos and a+b combos."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Choose a strategy.")
    raw = name.strip()
    if raw.lower() == "sma":
        return "sma", {"components": ["sma_cross"], "agreement": "all_agree", "threshold": 1.0}
    compact = raw.upper().replace(" ", "")
    for item in list_strategies():
        if item["name"].replace(" ", "").upper() == compact:
            spec = {key: value for key, value in item.items() if key != "name"}
            return item["name"], spec
    if "+" in raw:
        parts = [_component(part) for part in raw.split("+")]
        if len(set(parts)) != len(parts):
            raise ValueError("A combined strategy cannot repeat a component.")
        return "+".join(parts), {"components": parts, "agreement": "weighted_vote", "threshold": 0.5}
    component = _component(raw)
    return component, {"components": [component], "agreement": "all_agree", "threshold": 1.0}


def clamp_settings(components, settings, adjustments=None):
    """Keep only known keys for the given components, coerce types and clamp into bounds."""
    adjustments = adjustments if adjustments is not None else []
    clean = {}
    supplied = settings if isinstance(settings, dict) else {}
    if settings is not None and not isinstance(settings, dict):
        adjustments.append("Ignored non-mapping strategy settings.")
    for name in supplied:
        try:
            known = _component(name) in components
        except ValueError:
            known = False
        if not known:
            adjustments.append(f"Dropped settings for '{name}', which is not a component of this strategy.")
    lookup = {}
    for name, values in supplied.items():
        try:
            lookup[_component(name)] = values
        except ValueError:
            continue
    for component in components:
        bounds = PARAM_BOUNDS.get(component, {})
        values = lookup.get(component) or {}
        if not isinstance(values, dict):
            adjustments.append(f"Ignored non-mapping settings for {component}.")
            values = {}
        result = {}
        for key, value in values.items():
            if key not in bounds:
                adjustments.append(f"Dropped unknown parameter {component}.{key}.")
                continue
            kind, low, high, default = bounds[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                adjustments.append(f"Replaced invalid {component}.{key} with {default}.")
                value = default
            clamped = min(max(value, low), high)
            clamped = int(round(clamped)) if kind == "int" else float(clamped)
            if clamped != value:
                adjustments.append(f"Clamped {component}.{key} from {value} to {clamped}.")
            result[key] = clamped
        pair = ORDERED_PAIRS.get(component)
        if pair:
            low_key, high_key = pair
            low_value = result.get(low_key, bounds[low_key][3])
            high_value = result.get(high_key, bounds[high_key][3])
            if not low_value < high_value:
                adjustments.append(f"Reset {component} {low_key}/{high_key} to defaults because "
                                   f"{low_key} must be below {high_key}.")
                result.pop(low_key, None)
                result.pop(high_key, None)
        clean[component] = result
    return clean


def signal_series(strategy, bars, settings=None, *, short=None, long=None):
    """Return one combined vote per bar. Every vote uses bars[:i + 1] only.

    Mirrors indicators.evaluate_strategy() bar by bar but evaluates each component series
    once, so a backtest is O(N) rather than O(N^2).
    """
    name, spec = resolve_strategy(strategy)
    components = list(spec["components"])
    settings = clamp_settings(components, settings)
    if name == "sma":
        settings["sma_cross"] = {"short": short or 2, "long": long or 3}
        if settings["sma_cross"]["short"] >= settings["sma_cross"]["long"]:
            raise ValueError("The short window must be smaller than the long window.")
    weights = spec.get("weights") or {}
    series = {component: evaluate_signal(component, bars, settings.get(component) or {})
              for component in components}
    agreement = spec.get("agreement", "weighted_vote")
    threshold = float(spec.get("threshold", 1.0 if agreement == "all_agree" else 0.5))
    regime_filter = spec.get("regime_filter")
    if regime_filter is True:
        regime_filter = {"component": "adx", "allow": ["trend"]}
    votes = []
    for index in range(len(bars)):
        points = {component: series[component][index] for component in components}
        ready = all(point["ready"] for point in points.values())
        signal = 0
        if ready:
            blocked = False
            if regime_filter:
                component = _component(regime_filter.get("component", "adx"))
                allowed = regime_filter.get("allow", ["trend"])
                allowed = [allowed] if isinstance(allowed, str) else allowed
                blocked = points[component].get("regime", "unknown") not in allowed
            if not blocked:
                values = [point["signal"] for point in points.values()]
                if agreement == "all_agree":
                    if values and all(value == values[0] and value != 0 for value in values):
                        signal = values[0]
                else:
                    total = sum(float(weights.get(c, 1)) for c in components)
                    score = sum(float(weights.get(c, 1)) * points[c]["signal"] for c in components) / total
                    if abs(score) >= threshold:
                        signal = 1 if score > 0 else -1
        votes.append(signal)
    return name, settings, votes


def regime_series(bars):
    """Causal ADX trend/range labels shared with paper and live automation."""
    return exit_regimes(bars)


def atr_series(bars, period, *, live_rules=False):
    """Causal Wilder ATR per bar (None while warming up). ``live_rules`` (every sweep) matches risk.average_true_range:
    a true range needs the previous close, so the first bar has none and the ATR is ready on bar ``period + 1``. The
    default counts the first bar's high - low and is ready one bar earlier, which keeps earlier results reproducible."""
    values, previous, average, seed = [], None, None, []
    for bar in bars:
        high, low = bar["high"], bar["low"]
        if previous is None and live_rules:
            previous = bar["close"]
            values.append(None)
            continue
        true_range = high - low if previous is None else max(high - low, abs(high - previous), abs(low - previous))
        previous = bar["close"]
        if average is None:
            seed.append(true_range)
            if len(seed) == period:
                average = sum(seed) / period
        else:
            average = (average * (period - 1) + true_range) / period
        values.append(average)
    return values


# ---------------------------------------------------------------------------
# Bars. Only completed regular-session bars inside [start, end) are used.

def _parse(timestamp):
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(UTC)


def _iso(moment):
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _session(moment, cache):
    day = moment.astimezone(EASTERN).date()
    if day not in cache:
        cache[day] = session_bounds(day)
    return cache[day]


def _day_volume(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    return None


def _observation_minutes(db, symbol, source, start, end, through_id):
    """Minute OHLCV plus the last recorded bid/ask per minute, from non-revised observations."""
    rows = db.execute(
        """WITH known AS (
               SELECT id, source_time_ms, source_message_json AS message, revision_of_id
               FROM observations WHERE source = ? AND ticker = ? AND received_at_utc >= ?
                 AND received_at_utc < ? AND id <= ? AND source_time_ms < ?)
           SELECT source_time_ms, message ->> '$.price', message ->> '$.day_volume',
                  message ->> '$.bid', message ->> '$.ask'
           FROM known WHERE id NOT IN (SELECT revision_of_id FROM known WHERE revision_of_id IS NOT NULL)
           ORDER BY source_time_ms, id""",
        (source, symbol, stamp(start), stamp(end), through_id or 2**63 - 1, int(end.timestamp() * 1000)))
    minutes, previous_total, previous_minute = {}, None, None
    for source_ms, price, day_volume, bid, ask in rows:
        try:
            price = float(price)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(price) or price <= 0:
            continue
        minute = source_ms // 60_000
        bar = minutes.get(minute)
        if bar is None:
            bar = minutes[minute] = {"timestamp": _iso(datetime.fromtimestamp(minute * 60, UTC)),
                                     "open": price, "high": price, "low": price, "close": price,
                                     "volume": 0, "bid": None, "ask": None}
        bar["high"], bar["low"], bar["close"] = max(bar["high"], price), min(bar["low"], price), price
        # Same session-volume differencing as candles.load_observed_minutes().
        total = _day_volume(day_volume)
        gap = previous_minute is not None and minute - previous_minute > 1
        if total is None or previous_total is None or total < previous_total or gap:
            bar["volume"] = None
        elif bar["volume"] is not None:
            bar["volume"] += total - previous_total
        previous_total, previous_minute = total, minute
        try:
            bid, ask = float(bid), float(ask)
        except (TypeError, ValueError):
            continue
        if 0 < bid < ask and math.isfinite(ask):
            bar["bid"], bar["ask"] = bid, ask
    return minutes


def _provider_minutes(db, symbol, start, end):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='webull_bars'").fetchone():
        return {}
    rows = db.execute(
        """SELECT minute, open, high, low, close, volume FROM webull_bars
           WHERE symbol = ? AND session = 'RTH' AND minute >= ? AND minute < ?
           ORDER BY minute, acquired""", (symbol, _iso(start), _iso(end)))
    minutes = {}
    for minute, open_, high, low, close, volume in rows:
        if None in (open_, high, low, close) or high < low:
            continue
        minutes[int(_parse(minute).timestamp()) // 60] = {
            "timestamp": minute, "open": float(open_), "high": float(high), "low": float(low),
            "close": float(close), "volume": volume, "bid": None, "ask": None}
    return minutes


def load_bars(db_path, symbol, source, start, end, *, bar_source="auto", through_id=None, interval=1):
    """Completed regular-session bars with start <= bar open and bar close <= end."""
    if not Path(db_path).exists():
        raise ValueError("Record market observations before running a backtest.")
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        minutes = {}
        if bar_source in ("auto", "webull_bars"):
            minutes.update(_provider_minutes(db, symbol, start, end))
        if bar_source in ("auto", "observations"):
            observed = _observation_minutes(db, symbol, source, start, end, through_id)
            for key, bar in observed.items():
                if key in minutes:
                    # Provider OHLCV wins; keep any recorded quote for spread estimates.
                    minutes[key]["bid"], minutes[key]["ask"] = bar["bid"], bar["ask"]
                else:
                    minutes[key] = bar
    sessions, bars = {}, []
    for key in sorted(minutes):
        opened = datetime.fromtimestamp(key * 60, UTC)
        bounds = _session(opened, sessions)
        if not bounds or not bounds[0] <= opened < bounds[1] or opened < start or opened + MINUTE > end:
            continue
        bars.append(minutes[key])
    return aggregate(bars, interval, sessions) if interval > 1 else bars


def aggregate(bars, interval, sessions=None):
    """Session-aligned N-minute bars. A bucket is kept only when its full span is covered."""
    sessions = sessions if sessions is not None else {}
    buckets, order = {}, []
    for bar in bars:
        opened = _parse(bar["timestamp"])
        session_open, session_close = _session(opened, sessions)
        offset = int((opened - session_open).total_seconds() // 60) // interval * interval
        bucket_open = session_open + timedelta(minutes=offset)
        key = _iso(bucket_open)
        if key not in buckets:
            buckets[key] = {**bar, "timestamp": key, "_end": min(bucket_open + timedelta(minutes=interval),
                                                                  session_close), "_last": opened}
            order.append(key)
            continue
        item = buckets[key]
        item["high"], item["low"], item["close"] = max(item["high"], bar["high"]), min(item["low"], bar["low"]), bar["close"]
        item["volume"] = None if item["volume"] is None or bar["volume"] is None else item["volume"] + bar["volume"]
        if bar.get("bid") is not None:
            item["bid"], item["ask"] = bar["bid"], bar["ask"]
        item["_last"] = opened
    result = []
    for key in order:
        item = buckets.pop(key)
        if item.pop("_last") + MINUTE >= item.pop("_end"):
            result.append(item)
    return result


# ---------------------------------------------------------------------------
# Deterministic bar engine (Tier 1: zero model calls, zero network).

def effective_delay_ms(request):
    """Explicit exec_delay_ms wins; otherwise the horizon default; otherwise 0 (legacy behaviour)."""
    if request.exec_delay_ms is not None:
        return int(request.exec_delay_ms)
    return HORIZON_EXEC_DELAY_MS.get(request.horizon, 0) if request.horizon else 0


def delay_adverse(bar, delay_ms, interval_minutes):
    """Extra adverse price movement (>= 0) for a market order delayed by ``delay_ms``.

    Estimated from a COMPLETED bar's High-Low range (never the fill bar's future path), scaled by
    sqrt(delay / bar length) and capped at DELAY_RANGE_FRACTION of the range. Never favorable."""
    if not delay_ms or bar is None:
        return 0.0
    span = max(0.0, float(bar["high"]) - float(bar["low"]))
    bar_ms = interval_minutes * 60_000
    return DELAY_RANGE_FRACTION * span * math.sqrt(min(1.0, delay_ms / bar_ms))


class _Costs:
    def __init__(self, request):
        self.r = request
        self.delay_ms = effective_delay_ms(request)

    def delay(self, estimate_bar):
        return delay_adverse(estimate_bar, self.delay_ms, self.r.interval_minutes)

    def half_spread(self, price, quote_bar):
        bid, ask = (quote_bar or {}).get("bid"), (quote_bar or {}).get("ask")
        if bid is not None and ask is not None and 0 < bid <= ask:       # locked (bid = ask) is a measured zero spread
            return (ask - bid) / 2, "recorded"
        return max(self.r.min_half_spread, price * self.r.half_spread_bps / 10_000), "assumed"

    def slippage(self, price):
        return price * self.r.slippage_bps / 10_000

    def commission(self, quantity):
        per = self.r.commission_per_contract if self.r.multiplier > 1 else self.r.commission_per_share
        return per * quantity

    def regulatory(self, quantity, price, selling):
        if not selling:
            return 0.0
        notional = quantity * price * self.r.multiplier
        return notional * self.r.sec_fee_per_million / 1_000_000 + min(self.r.taf_per_share * quantity, self.r.taf_max)


def _fill(costs, side, reference, quantity, quote_bar, *, limit=False):
    """Fill one side. Market orders cross half the spread, slip and pay the latency move; limits fill
    at the limit. ``quote_bar`` is the last completed bar (spread and delay estimates)."""
    half, quote = costs.half_spread(reference, quote_bar)
    if limit:
        half = slip = delay = 0.0
    else:
        slip = costs.slippage(reference)
        delay = costs.delay(quote_bar)
    sign = 1 if side == "buy" else -1
    price = reference + sign * (half + slip + delay)
    multiplier = costs.r.multiplier
    return {
        "side": side, "reference": reference, "price": price, "quantity": quantity,
        "spread_cost": half * quantity * multiplier, "slippage_cost": slip * quantity * multiplier,
        "delay_cost": delay * quantity * multiplier,
        "commission": costs.commission(quantity), "fees": costs.regulatory(quantity, price, side == "sell"),
        "quote": quote,
    }


def position_size(equity, risk_pct, stop_distance, slippage, multiplier, price, cash_limit):
    """risk.position_size() (floor((Equity*RiskPct)/((StopDist+Slippage)*Multiplier))), capped by cash."""
    if stop_distance <= 0 or price <= 0:
        return 0
    by_risk = risk_position_size(equity, risk_pct, stop_distance, slippage, multiplier)
    by_cash = math.floor(cash_limit / (price * multiplier))
    return max(0, min(by_risk, by_cash))


def _flatten_at(moment, request):
    hour, minute = (int(part) for part in request.flatten_time.split(":"))
    local = moment.astimezone(EASTERN)
    return local.timetz().replace(tzinfo=None) >= clock_time(hour, minute)


def load_exit_profile(value):
    """None, or a validated backend/exits.py ExitProfile from a dict/ExitProfile."""
    if value is None:
        return None
    from . import exits
    return exits.ExitProfile.from_dict(value).validated()


STOP_REASONS = ("stop_loss", "trailing_stop", "break_even_stop")
LIMIT_REASONS = ("take_profit", "scale_out")


def simulate_bars(bars, request, plan=None):
    """Walk completed bars. Decide on bar i's close; act no earlier than bar i+1's open.

    With an exit profile (request.exit_profile or plan["exit_profile"]) the ATR stop/target and
    signal-exit rules are replaced by backend/exits.py evaluate() per completed bar."""
    costs = _Costs(request)
    plan = plan or {}
    risk = {"risk_pct": request.risk_pct, "stop_atr": request.stop_atr, "target_atr": request.target_atr,
            **(plan.get("risk") or {})}
    schedule = plan.get("regime_schedule") or {}
    primary = plan.get("primary") or request.strategy
    settings_by_strategy = plan.get("settings") or {}
    names = [primary] + [name for name in schedule.values() if name not in (primary, "flat")]
    series, resolved = {}, {}
    precomputed = plan.get("votes") or {}
    for name in dict.fromkeys(names):
        supplied = settings_by_strategy.get(name, request.strategy_settings if name == request.strategy else None)
        if name in precomputed:
            # Causal votes computed once over a longer series by the caller (each vote uses bars[:i+1]).
            votes = list(precomputed[name])
            if len(votes) != len(bars):
                raise ValueError("Precomputed votes must match the bars.")
            canonical, spec = resolve_strategy(name)
            settings = clamp_settings(spec["components"], supplied)
        else:
            canonical, settings, votes = signal_series(name, bars, supplied, short=request.short, long=request.long)
        series[name], resolved[name] = votes, {"strategy": canonical, "settings": settings}
    regimes = regime_series(bars) if schedule else ["unknown"] * len(bars)
    atrs = (list(plan["atrs"]) if plan.get("atrs") is not None
            else atr_series(bars, request.atr_period, live_rules=bool(plan.get("live_rules"))))
    if len(atrs) != len(bars):
        raise ValueError("Precomputed ATR values must match the bars.")
    # Bars before trade_from only warm indicators up: no decisions, fills or equity points there.
    trade_from = max(0, int(plan.get("trade_from") or 0))
    profile = load_exit_profile(plan.get("exit_profile", request.exit_profile))
    if profile is not None and profile.regime_exit and not schedule:
        regimes = list(plan["regimes"]) if plan.get("regimes") is not None else regime_series(bars)
    if len(regimes) != len(bars):
        raise ValueError("Precomputed regime labels must match the bars.")
    if profile is not None:
        from . import exits
    # An explicit exit profile owns session flattening. In particular, swing profiles with
    # flatten="none" must not inherit BacktestRequest.flatten_eod's legacy True default.
    flatten_eod = request.flatten_eod if profile is None else profile.flatten in ("session_close", "zero_dte")
    bar_minutes = timedelta(minutes=request.interval_minutes)
    multiplier = request.multiplier
    sessions = {}
    times = [_parse(bar["timestamp"]) for bar in bars]
    day = [moment.astimezone(EASTERN).date() for moment in times]

    cash = float(request.starting_equity)
    position = None  # {"direction", "quantity", "entry": fill, "stop", "target", "risk", "index"}
    pending = None   # {"action": "enter"/"exit", "direction", "signal_index", "reason"}
    trades, curve, skipped = [], [], []
    totals = {"spread_cost": 0.0, "slippage_cost": 0.0, "commission": 0.0, "fees": 0.0}
    if costs.delay_ms:
        totals["delay_cost"] = 0.0
    quote_counts = {"recorded": 0, "assumed": 0}
    entry_quotes = {"recorded": 0, "assumed": 0, "refused": 0}
    # Horizon runs (the scorecard path) refuse the stock quotes the live entry gate refuses.
    quote_limits = stock_limits_for(request.horizon) if request.horizon and multiplier == 1 else None
    # plan["live_rules"] (the sweep): re-entry cooldown, trailing on the entry ATR and the position cap checked on the
    # price really paid, as the live engine does.
    live_rules = bool(plan.get("live_rules"))
    exited_at = None  # last exit time, for the cooldown

    def book(fill):
        for key in totals:
            totals[key] += fill[key]
        quote_counts[fill["quote"]] += 1

    def open_position(index, direction, signal_index):
        nonlocal cash, position
        bar = bars[index]
        reference = bar["open"]
        atr = atrs[signal_index]
        if atr is None or atr <= 0:
            skipped.append({"time": bar["timestamp"], "reason": "ATR is still warming up."})
            return
        stop_distance = (profile.stop_atr if profile is not None else risk["stop_atr"]) * atr
        equity = cash
        signal_bar = bars[signal_index]
        paid = reference
        if live_rules:
            paid += costs.half_spread(reference, signal_bar)[0] + costs.slippage(reference) + costs.delay(signal_bar)
        quantity = position_size(equity, risk["risk_pct"], stop_distance, costs.slippage(reference), multiplier,
                                 paid, cash * request.max_position_pct)
        if quantity < 1:
            skipped.append({"time": bar["timestamp"], "reason": "Risk sizing rounds below one unit."})
            return
        # No quote at all: the assumed spread is charged. A supplied quote must pass the live gate, so a crossed or
        # one-sided one refuses the entry instead of counting as absent.
        if quote_limits is not None and (signal_bar.get("bid") is not None or signal_bar.get("ask") is not None):
            rejects, metrics = check_spread(signal_bar, quote_limits)
            if rejects:
                pct = metrics.get("spread_pct")
                entry_quotes["refused"] += 1
                skipped.append({"time": bar["timestamp"], "reason": "Entry quote refused: " + (
                    rejects[0].message if pct is None else f"measured spread {pct * 10_000:.1f} bp is wider than the "
                    f"{request.horizon} entry cap of {quote_limits.max_spread_pct * 10_000:g} bp.")})
                return
        state = None
        if profile is not None:
            try:
                state = exits.open_state(profile, "long" if direction > 0 else "short", reference, quantity, atr)
            except ValueError as error:
                skipped.append({"time": bar["timestamp"], "reason": f"Exit profile rejected the entry: {error}"})
                return
        fill = _fill(costs, "buy" if direction > 0 else "sell", reference, quantity, signal_bar)
        entry_quotes[fill["quote"]] += 1
        book(fill)
        cash -= direction * fill["price"] * quantity * multiplier + fill["commission"] + fill["fees"]
        if state is not None:
            stop, target = state.stop, state.target
        else:
            stop = reference - direction * stop_distance
            target = reference + direction * risk["target_atr"] * atr if risk["target_atr"] > 0 else None
        position = {"direction": direction, "quantity": quantity, "original_quantity": quantity, "entry": fill,
                    "index": index, "stop": stop, "target": target,
                    "risk": stop_distance * quantity * multiplier, "time": bar["timestamp"],
                    "strategy": active_name(signal_index), "regime": regimes[signal_index], "exit_state": state,
                    "atr": atr, "closed_legs": []}

    def close_position(index, reference, reason, *, limit=False, quote_bar=None, units=None, signal_exit=None):
        nonlocal cash, position, exited_at
        direction = position["direction"]
        quantity = position["quantity"] if units is None else min(units, position["quantity"])
        # Entry costs are charged pro rata when a partial (scale-out) closes part of the position.
        share = quantity / position["original_quantity"]
        fill = _fill(costs, "sell" if direction > 0 else "buy", reference, quantity,
                     quote_bar if quote_bar is not None else bars[max(index - 1, 0)], limit=limit)
        book(fill)
        cash += direction * fill["price"] * quantity * multiplier - fill["commission"] - fill["fees"]
        entry = position["entry"]
        gross = direction * (reference - entry["reference"]) * quantity * multiplier
        trade_costs = sum(entry[key] * share + fill[key] for key in totals)
        net = direction * (fill["price"] - entry["price"]) * quantity * multiplier - (
            entry["commission"] * share + entry["fees"] * share + fill["commission"] + fill["fees"])
        trade_risk = position["risk"] * share
        leg = {
            "entry_time": position["time"], "exit_time": bars[index]["timestamp"],
            "direction": "long" if direction > 0 else "short", "quantity": quantity,
            "entry_reference": round(entry["reference"], 6), "entry_price": round(entry["price"], 6),
            "exit_reference": round(reference, 6), "exit_price": round(fill["price"], 6),
            "stop": round(position["stop"], 6),
            "target": round(position["target"], 6) if position["target"] is not None else None,
            "exit_reason": reason, "bars_held": index - position["index"] + 1,
            "gross_pnl": round(gross, 6), "costs": round(trade_costs, 6), "net_pnl": round(net, 6),
            "risk": round(trade_risk, 6),
            "r_multiple": round(net / trade_risk, 6) if trade_risk > 0 else None,
            "strategy": position["strategy"], "regime": position["regime"],
        }
        if signal_exit is not None:
            leg.update(exit_signal_time=signal_exit[0].isoformat(), exit_regime=signal_exit[1])
        if quantity >= position["quantity"]:
            legs = position["closed_legs"] + [leg]
            trade = dict(leg)
            trade.update(
                quantity=sum(item["quantity"] for item in legs),
                gross_pnl=round(sum(item["gross_pnl"] for item in legs), 6),
                costs=round(sum(item["costs"] for item in legs), 6),
                net_pnl=round(sum(item["net_pnl"] for item in legs), 6),
                risk=round(sum(item["risk"] for item in legs), 6),
                legs=legs,
            )
            trade["r_multiple"] = round(trade["net_pnl"] / trade["risk"], 6) if trade["risk"] > 0 else None
            trades.append(trade)
            position = None
            # A time exit is known only at this bar's close, so the live order fills inside the next bar.
            exited_at = times[index] + bar_minutes + timedelta(seconds=1 if quote_bar is not None else 0)
        else:
            position["closed_legs"].append(leg)
            position["quantity"] -= quantity

    def apply_profile(index, bar, bounds, vote):
        """Run exits.evaluate on this completed bar and book its actions."""
        nonlocal pending
        state, direction = position["exit_state"], position["direction"]
        moment = times[index]
        closes_at = moment + bar_minutes
        if bounds:
            closes_at = min(closes_at, bounds[1])
        regime = regimes[index]
        entry = position["entry"]
        per_unit = 2 * abs(entry["price"] - entry["reference"]) + 2 * (
            entry["commission"] + entry["fees"]) / max(position["original_quantity"], 1) / multiplier
        ctx = {"now": closes_at, "atr": position["atr"] if live_rules else atrs[index], "signal_flipped": vote == -direction,
               "regime_ok": exits.regime_ok(regime),
               "session_close": bounds[1] if bounds and flatten_eod else None,
               "cost_allowance_per_unit": per_unit}
        actions = exits.evaluate(profile, state, bar, ctx)
        applied = []
        for action in actions:
            if position is None:
                break
            if action.kind == "reduce":
                units = int(action.quantity or 0)
                if units >= 1:
                    close_position(index, action.price, "scale_out", limit=True, units=units)
                    applied.append(action)
            elif action.kind == "exit":
                if action.reason in LIMIT_REASONS:
                    close_position(index, action.price, action.reason, limit=True)
                elif action.reason in STOP_REASONS:
                    gap = index != position["index"] and action.price == bar["open"]
                    close_position(index, action.price, action.reason + ("_gap" if gap else ""))
                elif action.reason in ("signal_reversal", "regime_exit"):
                    # These facts become known only at this completed bar's close. Queue the market
                    # exit so it crosses costs at the next bar's open, like the legacy signal path.
                    pending = {"action": "exit", "direction": 0, "signal_index": index,
                               "reason": action.reason, "signal_exit": (closes_at, regime)}
                else:
                    close_position(index, action.price, action.reason, quote_bar=bar)
            else:
                applied.append(action)
        if position is not None:
            new_state = exits.apply_actions(profile, state, bar, applied)
            position["exit_state"], position["stop"] = new_state, new_state.stop

    def active_name(index):
        if not schedule:
            return primary
        return schedule.get(regimes[index], primary)

    for index, bar in enumerate(bars):
        if index < trade_from:
            continue
        moment = times[index]
        bounds = _session(moment, sessions)
        last_in_session = index + 1 == len(bars) or day[index + 1] != day[index]
        session_end = bounds and moment + timedelta(minutes=request.interval_minutes) >= bounds[1]
        flatten = request.zero_dte and _flatten_at(moment, request)
        new_session = index > trade_from and day[index] != day[index - 1]
        if pending and new_session and flatten_eod:
            skipped.append({"time": bar["timestamp"], "reason": "Signal expired at the session close."})
            pending = None

        # 1. Orders decided on the previous close execute at this open.
        if pending:
            order, pending = pending, None
            if order["action"] in ("exit", "reverse") and position:
                close_position(index, bar["open"], order["reason"], signal_exit=order.get("signal_exit"))
            if order["action"] in ("enter", "reverse") and not position:
                if flatten:
                    skipped.append({"time": bar["timestamp"], "reason": "No 0DTE entries after the flatten time."})
                else:
                    open_position(index, order["direction"], order["signal_index"])

        # 2. Mandatory 0DTE flatten.
        if position and flatten:
            close_position(index, bar["open"], "0dte_flatten")

        name = active_name(index)
        vote = 0 if name == "flat" else series[name][index]

        # 3. Gap through stop/target at the open, then intrabar High/Low (stop wins ties).
        if position and profile is not None:
            apply_profile(index, bar, bounds, vote)
        elif position:
            direction, stop, target = position["direction"], position["stop"], position["target"]
            half, _ = costs.half_spread(bar["open"], bars[index - 1] if index else bar)
            entered_here = position["index"] == index
            if not entered_here and direction * (bar["open"] - stop) <= 0:
                close_position(index, bar["open"], "stop_gap")
            elif not entered_here and target is not None and direction * (bar["open"] - direction * half - target) >= 0:
                close_position(index, bar["open"], "target_gap")
            else:
                adverse = bar["low"] if direction > 0 else bar["high"]
                favorable = bar["high"] if direction > 0 else bar["low"]
                if direction * (adverse - stop) <= 0:
                    close_position(index, stop, "stop")
                elif target is not None and direction * (favorable - direction * half - target) >= 0:
                    close_position(index, target, "target", limit=True)

        # 4. Time exits at this bar's close.
        if (position and profile is None and request.max_hold_bars
                and index - position["index"] + 1 >= request.max_hold_bars):
            close_position(index, bar["close"], "max_hold", quote_bar=bar)
        if position and last_in_session and flatten_eod:
            close_position(index, bar["close"], "session_close" if session_end else "end_of_data", quote_bar=bar)
        if position and index + 1 == len(bars):
            close_position(index, bar["close"], "end_of_test", quote_bar=bar)

        # 5. Mark to market on the close.
        mark = cash + (position["direction"] * position["quantity"] * bar["close"] * multiplier if position else 0.0)
        curve.append({"time": bar["timestamp"], "equity": mark})

        # 6. Decide on this completed bar for the next open.
        if last_in_session and flatten_eod or index + 1 == len(bars):
            continue
        if position and profile is not None:
            pass  # the exit profile owns every exit (signal reversal included)
        elif position:
            if vote == -position["direction"]:
                reverse = request.allow_short or vote > 0
                pending = {"action": "reverse" if reverse else "exit", "direction": vote,
                           "signal_index": index, "reason": "signal_exit"}
            elif name == "flat":
                pending = {"action": "exit", "direction": 0, "signal_index": index, "reason": "regime_flat"}
        elif live_rules and not reentry_ready(exited_at, moment, moment + bar_minutes):
            pass
        elif vote > 0 or (vote < 0 and request.allow_short):
            pending = {"action": "enter", "direction": vote, "signal_index": index, "reason": "signal"}

    return {"trades": trades, "curve": curve, "skipped": skipped, "totals": totals,
            "quote_counts": quote_counts, "entry_quotes": entry_quotes, "ending_equity": cash, "resolved": resolved,
            "regimes": regimes, "risk": risk, "schedule": schedule}


# ---------------------------------------------------------------------------
# Metrics.

def _mean(values):
    return sum(values) / len(values) if values else 0.0


def ratio_metrics(equities, periods_per_year, *, periodic_cash_return=0.0):
    """Annualized Sharpe and Sortino of period equity returns above the stated cash return."""
    if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
           for value in equities):
        return None, None
    returns = [b / a - 1 - periodic_cash_return for a, b in zip(equities, equities[1:]) if a > 0]
    if len(returns) < 2:
        return None, None
    mean = _mean(returns)
    variance = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    deviation = math.sqrt(variance)
    downside = math.sqrt(sum(min(r, 0.0) ** 2 for r in returns) / len(returns))
    scale = math.sqrt(periods_per_year)
    sharpe = mean / deviation * scale if deviation > 0 else None
    sortino = mean / downside * scale if downside > 0 else None
    return sharpe, sortino


def daily_ratio_metrics(closing_equities, starting_equity, *, cash_annual_rate=DEFAULT_CASH_ANNUAL_RATE):
    """Session-close equity returns, annualized at 252 sessions."""
    daily_cash = (1 + cash_annual_rate) ** (1 / 252) - 1
    sharpe, sortino = ratio_metrics([starting_equity, *closing_equities], 252, periodic_cash_return=daily_cash)
    return {"daily_sharpe": sharpe, "daily_sortino": sortino, "daily_observations": len(closing_equities),
            "daily_risk_free_annual_rate": cash_annual_rate}


def tax_scenarios(net_pnl, short_term_rate, ltcg_rate=DEFAULT_LTCG_SCENARIO_RATE):
    """Flat-rate scenarios on a net gain. Actual tax treatment depends on the holding period and account."""
    return {"pre_tax_net_pnl": net_pnl,
            "short_term": {"rate": validate_rate(short_term_rate), **after_tax([net_pnl], short_term_rate)},
            "ltcg": {"rate": validate_rate(ltcg_rate), **after_tax([net_pnl], ltcg_rate)},
            "basis": "Flat scenarios on the net gain, with no loss credit. LTCG assumes the gain qualifies for long-term treatment."}


def cash_benchmark(starting_equity, strategy_net, start, end, *, annual_rate=DEFAULT_CASH_ANNUAL_RATE,
                   ordinary_rate=DEFAULT_TAX_RATE):
    """Compounded cash over elapsed calendar time, with a flat ordinary-income scenario for the interest."""
    if not math.isfinite(annual_rate) or not 0 <= annual_rate <= 1:
        raise ValueError("Cash annual rate must be between 0 and 1.")
    if not start or not end:
        return {"status": "unavailable", "annual_rate": annual_rate}
    years = max(0.0, (_parse(end) - _parse(start)).total_seconds()) / (365.25 * 86400)
    earned = starting_equity * math.expm1(math.log1p(annual_rate) * years)
    return {"status": "ok", "annual_rate": annual_rate, "calendar_days": years * 365.25,
            "net_pnl": earned, "return_pct": 100 * earned / starting_equity if starting_equity else None,
            "strategy_pre_tax_net_pnl": strategy_net, "beats": strategy_net > earned,
            "ordinary_income": {"rate": validate_rate(ordinary_rate), **after_tax([earned], ordinary_rate)}}


def max_drawdown(equities):
    if not equities or any(isinstance(value, bool) or not isinstance(value, (int, float))
                           or not math.isfinite(value) for value in equities):
        return math.inf, math.inf
    peak, worst, worst_pct = None, 0.0, 0.0
    for value in equities:
        peak = value if peak is None or value > peak else peak
        drop = peak - value
        if drop > worst:
            worst = drop
        if peak > 0 and drop / peak > worst_pct:
            worst_pct = drop / peak
    return worst, worst_pct * 100


def summarize(trades, curve, totals, starting_equity, interval_minutes=1):
    equities = [starting_equity] + [point["equity"] for point in curve]
    ending = equities[-1]
    net = ending - starting_equity
    gross = sum(trade["gross_pnl"] for trade in trades)
    total_costs = sum(totals.values())
    wins = [trade["net_pnl"] for trade in trades if trade["net_pnl"] > 0]
    losses = [trade["net_pnl"] for trade in trades if trade["net_pnl"] < 0]
    r_values = [trade["r_multiple"] for trade in trades if trade["r_multiple"] is not None]
    drawdown, drawdown_pct = max_drawdown(equities)
    sharpe, sortino = ratio_metrics(equities, periods_per_year(interval_minutes))
    return {
        "starting_equity": starting_equity, "ending_equity": ending,
        "net_pnl": net, "gross_pnl": gross, "total_costs": total_costs,
        "return_pct": net / starting_equity * 100,
        "cost_drag_pct": total_costs / abs(gross) * 100 if gross else None,
        "cost_pct_of_equity": total_costs / starting_equity * 100,
        "max_drawdown": drawdown, "max_drawdown_pct": drawdown_pct,
        "profit_factor": sum(wins) / -sum(losses) if losses else None,
        "win_rate": len(wins) / len(trades) * 100 if trades else None,
        "expectancy_r": _mean(r_values) if r_values else None,
        "expectancy": net / len(trades) if trades else None,
        "sharpe": sharpe, "sortino": sortino,
        "trades": len(trades), "wins": len(wins), "losses": len(losses),
        "costs": dict(totals),
    }


def _rounded(value, places=6):
    if isinstance(value, float):
        return round(value, places)
    if isinstance(value, dict):
        return {key: _rounded(item, places) for key, item in value.items()}
    if isinstance(value, list):
        return [_rounded(item, places) for item in value]
    return value


def _thin(points, limit=1500):
    if len(points) <= limit:
        return points
    step = math.ceil(len(points) / limit)
    kept = points[::step]
    return kept if kept[-1] is points[-1] else kept + [points[-1]]


ASSUMPTIONS = [
    "Signals use completed bars only; an order decided on bar i's close fills at bar i+1's open.",
    "Market orders cross half the spread (recorded bid/ask when available, else the assumed half-spread) "
    "and pay slippage; take-profit limits fill at the limit once the bid side reaches it.",
    "Stops and targets are checked against each bar's High/Low. If both are touched in one bar the stop wins. "
    "An open beyond the stop or target fills at the open.",
    "Size = floor((Equity x RiskPct) / ((StopDist + Slippage) x Multiplier)), capped by available cash. "
    "StopDist = stop multiple x ATR at the signal bar.",
    "Sells pay the SEC fee on notional and FINRA TAF per unit; commissions are per share or per contract.",
    "Sharpe and Sortino use per-bar equity returns annualized with 252 x 390 / interval bars, risk-free 0.",
    "Daily Sharpe and Sortino use session-close equity returns above the configured cash rate, annualized over 252 sessions.",
    "Cost Drag % = total costs / |gross P&L| x 100.",
]


def run_engine(bars, request, plan=None):
    if not bars:
        raise ValueError("No completed regular-session bars in this time range.")
    result = simulate_bars(bars, request, plan)
    metrics = summarize(result["trades"], result["curve"], result["totals"],
                        float(request.starting_equity), request.interval_minutes)
    daily = {}
    for point in result["curve"]:
        daily[_parse(point["time"]).astimezone(EASTERN).date()] = point["equity"]
    metrics.update(daily_ratio_metrics(list(daily.values()), request.starting_equity,
                                       cash_annual_rate=request.cash_annual_rate))
    realized = math.fsum(trade["net_pnl"] for trade in result["trades"])
    tax_rate = DEFAULT_TAX_RATE if request.tax_rate is None else request.tax_rate
    metrics["tax_scenarios"] = tax_scenarios(realized, tax_rate, request.ltcg_tax_rate)
    start, final_bar = bars[0]["timestamp"], _parse(bars[-1]["timestamp"])
    bounds = session_bounds(final_bar.astimezone(EASTERN).date())
    end = final_bar + timedelta(minutes=request.interval_minutes)
    end = min(end, bounds[1]) if bounds else end
    cash = cash_benchmark(request.starting_equity, metrics["net_pnl"], start, end.isoformat(),
                          annual_rate=request.cash_annual_rate, ordinary_rate=tax_rate)
    assumptions = list(ASSUMPTIONS)
    delay_ms = effective_delay_ms(request)
    if delay_ms:
        assumptions.append(f"Execution delay {delay_ms} ms: every market fill also pays an adverse move of "
                           f"{DELAY_RANGE_FRACTION:g} x the last completed bar's High-Low range x "
                           "sqrt(delay / bar length), never favorable.")
    if (plan or {}).get("exit_profile", request.exit_profile) is not None:
        assumptions.append("Exits follow the exit profile (backend/exits.py): a gap through the stop fills at the "
                           "open, an intrabar stop wins over targets, targets and scale-outs fill as limits, "
                           "trailing and break-even stops apply from the next bar. No event calendar is replayed.")
    if request.tax_rate is not None:
        taxed = after_tax([trade["net_pnl"] for trade in result["trades"]], request.tax_rate)
        metrics.update(tax_rate=request.tax_rate, tax=taxed["tax"], net_pnl_after_tax=taxed["after_tax"])
        assumptions.append(f"Tax: flat {request.tax_rate:.0%} of the period's net realized gain; losses offset "
                           "gains in the period; no credit when the net is negative.")
    peak, curve = None, []
    for point in result["curve"]:
        peak = point["equity"] if peak is None or point["equity"] > peak else peak
        curve.append({"time": point["time"], "equity": point["equity"], "drawdown": peak - point["equity"]})
    quotes = sum(1 for bar in bars if bar.get("bid") is not None)
    return _rounded({
        "strategy": plan.get("primary") if plan else result["resolved"][next(iter(result["resolved"]))]["strategy"],
        "resolved": result["resolved"], "risk": result["risk"], "regime_schedule": result["schedule"],
        "bars": {"count": len(bars), "first": bars[0]["timestamp"], "last": bars[-1]["timestamp"],
                 "interval_minutes": request.interval_minutes, "with_quotes": quotes},
        "fills_by_quote": result["quote_counts"],
        "metrics": metrics, "cash_benchmark": cash, "trades": result["trades"], "skipped": result["skipped"][:200],
        "skipped_count": len(result["skipped"]), "equity_curve": _thin(curve),
        "assumptions": assumptions,
        "settings": {key: getattr(request, key) for key in (
            "risk_pct", "atr_period", "stop_atr", "target_atr", "half_spread_bps", "min_half_spread",
            "slippage_bps", "commission_per_share", "commission_per_contract", "sec_fee_per_million",
            "taf_per_share", "taf_max", "multiplier", "zero_dte", "flatten_time", "flatten_eod",
            "allow_short", "max_position_pct", "max_hold_bars", "starting_equity")},
    })


# ---------------------------------------------------------------------------
# Entry points.

def _legacy(db_path, request, start, end, symbol):
    pair = SmaPair(request.short, request.long)
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute(
            """SELECT id, source_time_ms, received_at_utc, source_message_json ->> '$.price', revision_of_id
               FROM observations WHERE source = ? AND ticker = ? AND received_at_utc >= ?
                 AND received_at_utc < ? AND id <= ? ORDER BY received_at_utc, id""",
            (request.source, symbol, stamp(start), stamp(end), request.through_id or 2**63 - 1),
        )
        return simulate(rows, pair, start)


def run_backtest(db_path, request, *, plan=None, ask=None):
    """Synchronous entry point. For strategy='ai' without a plan, runs the Tier 2 picker first."""
    start, end = request.start.astimezone(UTC), request.end.astimezone(UTC)
    if start >= end:
        raise ValueError("Choose an end after the start.")
    symbol = request.symbol.upper()
    if not Path(db_path).exists():
        raise ValueError("Record market observations before running a backtest.")
    if request.strategy.strip().lower() == "ai":
        if plan is None:
            from .strategy_picker import plan_for
            plan = asyncio.run(plan_for(db_path, request, ask=ask))
    else:
        resolve_strategy(request.strategy)
        plan = None
    try:
        legacy = _legacy(db_path, request, start, end, symbol)
        legacy_error = None
    except ValueError as error:
        legacy, legacy_error = None, str(error)
    bars = load_bars(db_path, symbol, request.source, start, end, bar_source=request.bar_source,
                     through_id=request.through_id, interval=request.interval_minutes)
    if legacy is None and not bars:
        raise ValueError(legacy_error or "No completed regular-session bars in this time range.")
    report = run_engine(bars, request, plan) if bars else None
    if report is not None and plan is not None:
        report["plan"] = plan
    result = {**request.model_dump(mode="json"), "symbol": symbol}
    if legacy is not None:
        result.update(legacy)
        result["receipt_audit"] = ("Receipt-clock SMA reference: one share, no spread, slippage or fees. "
                                   "Use report for cost-aware results.")
    else:
        result["receipt_audit"] = legacy_error
    result["report"] = report
    if report is None:
        result["report_error"] = "No completed regular-session bars in this time range."
    return result


async def run_backtest_async(db_path, request, *, ask=None):
    """Non-blocking entry point: the model call is awaited, the bar loop runs in a thread."""
    plan = None
    if request.strategy.strip().lower() == "ai":
        from .strategy_picker import plan_for
        plan = await plan_for(db_path, request, ask=ask)
    return await asyncio.to_thread(run_backtest, db_path, request, plan=plan)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("symbol")
    parser.add_argument("source", help="Recorded provider identifier, e.g. webull")
    parser.add_argument("start", help="Inclusive receipt time, ISO 8601 with timezone")
    parser.add_argument("end", help="Exclusive receipt time, ISO 8601 with timezone")
    parser.add_argument("--short", type=int, default=2)
    parser.add_argument("--long", type=int, default=3)
    parser.add_argument("--through-id", type=int)
    parser.add_argument("--strategy", default="sma", help="sma, a registry signal or combo (e.g. MACD+RSI), or ai")
    parser.add_argument("--bar-source", default="auto", choices=["auto", "observations", "webull_bars"])
    parser.add_argument("--interval-minutes", type=int, default=1, choices=[1, 5, 15, 30, 60, 390])
    parser.add_argument("--starting-equity", type=float, default=10_000)
    parser.add_argument("--risk-pct", type=float, default=0.005)
    parser.add_argument("--stop-atr", type=float, default=1.5)
    parser.add_argument("--target-atr", type=float, default=3.0)
    parser.add_argument("--half-spread-bps", type=float, default=1.0)
    parser.add_argument("--slippage-bps", type=float, default=1.0)
    parser.add_argument("--commission-per-share", type=float, default=0.0)
    parser.add_argument("--zero-dte", action="store_true", help="Flatten at --flatten-time ET (15:30-15:45)")
    parser.add_argument("--flatten-time", default="15:30")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--summary", action="store_true", help="Omit detailed candles and trades")
    args = vars(parser.parse_args())
    db, summary = args.pop("db"), args.pop("summary")
    try:
        result = run_backtest(db, BacktestRequest(**args))
    except (ValueError, sqlite3.Error) as error:
        parser.error(str(error))
    result.update(completed=len(result.get("candles", [])), crossovers=len(result.get("signals", [])))
    if summary:
        result.pop("candles", None)
        result.pop("signals", None)
        if result.get("report"):
            result["report"].pop("equity_curve", None)
            result["report"].pop("skipped", None)
    print(json.dumps(result, indent=2, default=str))


if __name__ == "__main__":
    main()
