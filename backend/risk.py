"""Portfolio preferences plus the Tier 1 deterministic risk layer (gates, sizing, exits)."""
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time as dtime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from math import floor, isfinite
from zoneinfo import ZoneInfo

from .timeframes import session_bounds

POLICIES = {
    "conservative": "Risk 0.5% of portfolio equity per entry (max 15% per position, up to 3 open positions). "
                    "Buy only when flat with no opposing active strategy and primary/multi-group confirmation. "
                    "Moves stops to break-even sooner and trails tighter within hard limits.",
    "balanced": "Risk 1% of portfolio equity per entry (max 20% per position, up to 5 open positions). "
                "Skips entries that oppose an active peer strategy; uses standard exit profile protection.",
    "aggressive": "Risk 1.5% of portfolio equity per entry (max 20% per position, up to 5 open positions). "
                  "Same entry checks and exits as balanced (entries that oppose an active peer strategy are "
                  "skipped); only the risk per entry is larger. Positions are never added to.",
}


@dataclass(frozen=True)
class RiskProfile:
    """Deterministic entry, sizing and position-management rules per risk level within hard caps.

    Hard stop distances, liquidity gates and mandatory/0DTE exits are never loosened by a risk level.
    """
    level: str
    risk_pct: float
    max_position_pct_cap: float
    max_positions_cap: int
    require_no_opposition: bool
    require_multi_confirm: bool
    breakeven_r_scale: float = 1.0
    trail_atr_scale: float = 1.0
    target_atr_scale: float = 1.0

    def to_dict(self):
        return asdict(self)


RISK_PROFILES = {
    "conservative": RiskProfile(
        level="conservative",
        risk_pct=0.005,
        max_position_pct_cap=0.15,
        max_positions_cap=3,
        require_no_opposition=True,
        require_multi_confirm=True,
        breakeven_r_scale=0.85,
        trail_atr_scale=0.90,
        target_atr_scale=0.90,
    ),
    "balanced": RiskProfile(
        level="balanced",
        risk_pct=0.01,
        max_position_pct_cap=0.20,
        max_positions_cap=5,
        require_no_opposition=True,
        require_multi_confirm=False,
        breakeven_r_scale=1.0,
        trail_atr_scale=1.0,
        target_atr_scale=1.0,
    ),
    "aggressive": RiskProfile(
        level="aggressive",
        risk_pct=0.015,
        max_position_pct_cap=0.20,
        max_positions_cap=5,
        require_no_opposition=True,
        require_multi_confirm=False,
        breakeven_r_scale=1.0,
        trail_atr_scale=1.0,
        target_atr_scale=1.0,
    ),
}

SMALL_PORTFOLIO_OPTION_THRESHOLD = Decimal("6000")
SMALL_PORTFOLIO_OPTION_MAX_PCT = Decimal("0.50")


def risk_profile(level):
    """Return the validated RiskProfile for ``level``, defaulting safely to balanced."""
    key = str(level or "balanced").strip().lower()
    return RISK_PROFILES.get(key, RISK_PROFILES["balanced"])


def risk_level(connection, book, change=None):
    if change is not None:
        connection.execute("""INSERT INTO paper_risk VALUES (?,?)
            ON CONFLICT(book) DO UPDATE SET level=excluded.level""", (book, change))
    row = connection.execute("SELECT level FROM paper_risk WHERE book=?", (book,)).fetchone()
    return row[0] if row else "balanced"


def apply_policy(facts, level):
    """Record the risk level, its policy text, structured profile and risk percent. Quantities come from
    size_entry, never from multiplying a fixed order size; order_size/sell_size stay only as legacy replay fields."""
    profile = risk_profile(level)
    facts.update(risk_level=profile.level, risk_policy=POLICIES[profile.level], risk_pct=RISK_PCT[profile.level],
                 risk_profile=profile.to_dict())


# ---------------------------------------------------------------------------
# Tier 1 deterministic risk layer: NBBO/liquidity entry gates, dollar-risk
# sizing, 0DTE session rules and explicit exit plans. Pure functions only: no
# I/O, no LLM calls, no wall-clock reads unless the caller omits ``now``.
# ---------------------------------------------------------------------------

EASTERN = ZoneInfo("America/New_York")
OPTION_MULTIPLIER = 100
STOCK_MULTIPLIER = 1

ZERO_DTE_ENTRY_CUTOFF = dtime(15, 30)
ZERO_DTE_FLATTEN_START = dtime(15, 30)
ZERO_DTE_FLATTEN_DEADLINE = dtime(15, 45)
SESSION_FLATTEN_LEAD = timedelta(minutes=5)

# Fraction of equity risked per trade for each existing risk level.
RISK_PCT = {"conservative": 0.005, "balanced": 0.01, "aggressive": 0.015}


@dataclass(frozen=True)
class LiquidityLimits:
    """Entry gate thresholds. A minimum of 0 disables that gate."""
    max_spread_abs: float = 0.50          # ask - bid, price units
    max_spread_pct: float = 0.10          # (ask - bid) / mid
    min_bid_size: int = 1
    min_ask_size: int = 1
    min_volume: int = 100
    min_open_interest: int = 500
    max_quote_age_ms: int = 30_000        # now - quote_time_ms
    max_future_skew_ms: int = 2_000       # quote stamped ahead of our clock
    max_feed_latency_ms: int = 5_000      # recv_ts_ms - quote_time_ms
    max_spot_skew_ms: int = 10_000        # |option quote_time - spot time|
    require_spot_sync: bool = True
    allow_delayed: bool = False           # any delay_minutes > 0 is rejected


OPTION_LIMITS = LiquidityLimits()
ZERO_DTE_LIMITS = LiquidityLimits(max_spread_abs=0.10, max_spread_pct=0.05, min_bid_size=10, min_ask_size=10,
                                  min_volume=1_000, min_open_interest=1_000, max_quote_age_ms=5_000,
                                  max_future_skew_ms=1_000, max_feed_latency_ms=2_000, max_spot_skew_ms=3_000)
# Stock spread caps scale with share price (Prompt 87, owner decision 2026-12-22): a stock entry passes when
# (ask - bid) / mid stays within its horizon's basis-point cap. There is no fixed dollar cap, so a $600 stock is no
# longer held to the 5-cent spread of a $100 stock, and a cheap stock is never allowed a wider spread in basis points
# than before. Scalp keeps the original 5 bps, intraday allows 10 bps and swing keeps 25 bps (a few cents is a small
# one-time cost against a multi-day move). Quote freshness at execution is unchanged for every horizon.
STOCK_SPREAD_BPS = {"scalp": 5, "intraday": 10, "swing": 25}
_UNCAPPED = float("inf")


def _stock_limits(bps):
    return LiquidityLimits(max_spread_abs=_UNCAPPED, max_spread_pct=bps / 10_000, min_bid_size=1, min_ask_size=1,
                           min_volume=0, min_open_interest=0, max_quote_age_ms=5_000, require_spot_sync=False)


STOCK_LIMITS = _stock_limits(STOCK_SPREAD_BPS["scalp"])
INTRADAY_STOCK_LIMITS = _stock_limits(STOCK_SPREAD_BPS["intraday"])
SWING_STOCK_LIMITS = _stock_limits(STOCK_SPREAD_BPS["swing"])
_STOCK_LIMITS_BY_HORIZON = {"intraday": INTRADAY_STOCK_LIMITS, "swing": SWING_STOCK_LIMITS}


def stock_limits_for(horizon):
    """Stock entry gate for a horizon. The spread cap is a price-scaled basis-point limit (STOCK_SPREAD_BPS); scalp
    and unknown horizons use the strictest (STOCK_LIMITS)."""
    return _STOCK_LIMITS_BY_HORIZON.get(horizon, STOCK_LIMITS)


# Wait after an exit before the same ticker may enter again: one full bar of the entry timeframe that starts after the
# exit, and at least this long. The live engine and the walk-forward sweep both use reentry_ready.
REENTRY_COOLDOWN = timedelta(minutes=5)


def reentry_ready(exited_at, signal_start, signal_end):
    """True when a completed signal bar may re-enter a ticker that was exited at ``exited_at`` (None: never exited)."""
    return exited_at is None or (signal_start >= exited_at and signal_end - exited_at >= REENTRY_COOLDOWN)


@dataclass(frozen=True)
class Reject:
    code: str
    message: str


@dataclass(frozen=True)
class GateResult:
    ok: bool
    reasons: tuple = ()
    metrics: dict = field(default_factory=dict)

    def to_dict(self):
        return {"ok": self.ok, "reasons": [asdict(r) for r in self.reasons], "metrics": dict(self.metrics)}

    @property
    def codes(self):
        return tuple(r.code for r in self.reasons)


def _num(value):
    """Finite float or None for missing/invalid input."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(str(value))
    except (TypeError, ValueError):
        return None
    return out if isfinite(out) else None


def _dec(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return out if out.is_finite() else None


def _quote_field(quote, *names):
    for name in names:
        if quote.get(name) is not None:
            return quote.get(name)
    return None


def quote_time_ms(quote):
    """Exchange/quote timestamp in epoch ms. Accepts ``quote_time_ms``, ``quote_time`` or ``time``."""
    value = _num(_quote_field(quote, "quote_time_ms", "quote_time", "time"))
    return int(value) if value and value > 0 else None


def to_ms(moment):
    """Epoch ms from an aware datetime or a number. Naive datetimes are rejected as ambiguous."""
    if isinstance(moment, datetime):
        if moment.tzinfo is None:
            raise ValueError("Use a timezone-aware datetime.")
        return int(moment.timestamp() * 1000)
    value = _num(moment)
    if value is None:
        raise ValueError("Invalid timestamp.")
    return int(value)


def to_eastern(moment=None):
    if moment is None:
        return datetime.now(EASTERN)
    if isinstance(moment, datetime):
        if moment.tzinfo is None:
            raise ValueError("Use a timezone-aware datetime.")
        return moment.astimezone(EASTERN)
    return datetime.fromtimestamp(to_ms(moment) / 1000, UTC).astimezone(EASTERN)


def check_spread(quote, limits=OPTION_LIMITS):
    bid, ask = _num(quote.get("bid")), _num(quote.get("ask"))
    metrics = {"bid": bid, "ask": ask}
    if bid is None or ask is None or bid <= 0 or ask <= 0:
        return [Reject("one_sided_quote", "Quote needs a positive bid and ask.")], metrics
    if ask < bid:
        return [Reject("crossed_quote", f"Crossed quote: bid {bid} above ask {ask}.")], metrics
    spread = round(ask - bid, 10)
    mid = (ask + bid) / 2
    pct = spread / mid
    metrics.update(spread=spread, mid=round(mid, 10), spread_pct=round(pct, 6))
    out = []
    if spread > limits.max_spread_abs + 1e-9:
        out.append(Reject("spread_abs_too_wide", f"Spread {spread:.4f} exceeds {limits.max_spread_abs:.4f}."))
    if pct > limits.max_spread_pct + 1e-12:
        out.append(Reject("spread_pct_too_wide", f"Spread {pct:.2%} of mid exceeds {limits.max_spread_pct:.2%}."))
    return out, metrics


def check_sizes(quote, limits=OPTION_LIMITS):
    out, metrics = [], {}
    for side, minimum in (("bid", limits.min_bid_size), ("ask", limits.min_ask_size)):
        size = _num(quote.get(f"{side}_size"))
        metrics[f"{side}_size"] = size
        if minimum <= 0:
            continue
        if size is None:
            out.append(Reject(f"missing_{side}_size", f"Quote has no {side} size."))
        elif size < minimum:
            out.append(Reject(f"{side}_size_too_small", f"{side.capitalize()} size {size:g} is below {minimum}."))
    return out, metrics


def check_activity(quote, limits=OPTION_LIMITS):
    out, metrics = [], {}
    for key, minimum, label in (("volume", limits.min_volume, "Volume"),
                                ("open_interest", limits.min_open_interest, "Open interest")):
        value = _num(quote.get(key))
        metrics[key] = value
        if minimum <= 0:
            continue
        if value is None:
            out.append(Reject(f"missing_{key}", f"{label} is unavailable."))
        elif value < minimum:
            out.append(Reject(f"{key}_too_low", f"{label} {value:g} is below {minimum}."))
    return out, metrics


def check_quote_age(quote, now, limits=OPTION_LIMITS):
    """Reject missing, stale, future-stamped or delayed-feed quotes."""
    now_ms = to_ms(now)
    stamp = quote_time_ms(quote)
    recv = _num(quote.get("recv_ts_ms"))
    # Providers may preserve both their declared delay and a caller-normalized delay_minutes. A zero in the
    # latter must never hide a positive venue declaration in the former.
    declared_delays = [_num(quote.get(name)) for name in ("delay_minutes", "delay")]
    delay = max((value for value in declared_delays if value is not None), default=0)
    flagged = quote.get("delayed") is True        # e.g. a delayed Schwab quote stored with only the flag
    metrics = {"quote_time_ms": stamp, "recv_ts_ms": int(recv) if recv else None, "delay_minutes": delay}
    out = []
    if (delay > 0 or flagged) and not limits.allow_delayed:
        out.append(Reject("delayed_quote", f"Quote is delayed {delay:g} minutes." if delay > 0
                          else "Quote is marked delayed (not real time)."))
    if stamp is None:
        out.append(Reject("missing_quote_time", "Quote has no timestamp."))
        return out, metrics
    age = now_ms - stamp
    metrics["quote_age_ms"] = age
    if age > limits.max_quote_age_ms:
        out.append(Reject("stale_quote", f"Quote is {age / 1000:.1f}s old; limit {limits.max_quote_age_ms / 1000:g}s."))
    elif -age > limits.max_future_skew_ms:
        out.append(Reject("quote_time_in_future", f"Quote is stamped {-age / 1000:.1f}s ahead of the clock."))
    if recv:
        latency = int(recv) - stamp
        metrics["feed_latency_ms"] = latency
        if latency > limits.max_feed_latency_ms:
            out.append(Reject("delayed_feed", f"Quote arrived {latency / 1000:.1f}s after its timestamp."))
        if now_ms - int(recv) > limits.max_quote_age_ms:
            out.append(Reject("stale_receipt", "Quote was received too long ago."))
    return out, metrics


def check_spot_sync(quote, spot_time_ms, limits=OPTION_LIMITS):
    """Option quote and underlying spot must be stamped close together (no delayed option vs live spot)."""
    stamp = quote_time_ms(quote)
    spot = _num(spot_time_ms)
    metrics = {"spot_time_ms": int(spot) if spot else None}
    if not limits.require_spot_sync:
        return [], metrics
    if not spot or spot <= 0:
        return [Reject("missing_spot_time", "Underlying spot has no timestamp.")], metrics
    if stamp is None:
        return [Reject("missing_quote_time", "Quote has no timestamp.")], metrics
    skew = abs(stamp - int(spot))
    metrics["spot_skew_ms"] = skew
    if skew > limits.max_spot_skew_ms:
        return [Reject("spot_option_desync",
                       f"Option and spot timestamps differ by {skew / 1000:.1f}s; limit {limits.max_spot_skew_ms / 1000:g}s.")], metrics
    return [], metrics


def entry_gates(quote, *, now, spot_time_ms=None, limits=OPTION_LIMITS):
    """Run every NBBO/liquidity/freshness gate and collect all reject reasons."""
    reasons, metrics = [], {}
    seen = set()
    for check in (lambda: check_spread(quote, limits), lambda: check_sizes(quote, limits),
                  lambda: check_activity(quote, limits), lambda: check_quote_age(quote, now, limits),
                  lambda: check_spot_sync(quote, spot_time_ms, limits)):
        rejects, values = check()
        metrics.update(values)
        for r in rejects:
            if r.code not in seen:
                seen.add(r.code)
                reasons.append(r)
    return GateResult(not reasons, tuple(reasons), metrics)


# --- Sizing ----------------------------------------------------------------

def position_size(equity, risk_pct, stop_distance, slippage=0, multiplier=STOCK_MULTIPLIER):
    """floor((Equity * RiskPct) / ((StopDist + Slippage) * Multiplier)); 0 for any invalid input."""
    e, r, s, slip, m = (_dec(v) for v in (equity, risk_pct, stop_distance, slippage, multiplier))
    if None in (e, r, s, slip, m) or e <= 0 or r <= 0 or r > 1 or s <= 0 or slip < 0 or m <= 0:
        return 0
    qty = ((e * r) / ((s + slip) * m)).to_integral_value(rounding=ROUND_FLOOR)
    return max(0, int(qty))


DEFAULT_MAX_POSITION_PCT = 0.25
DEFAULT_REDUCE_FRACTION = 0.5


MULTI_SLEEVE_TARGET_VOL = {"conservative": .12, "balanced": .18, "aggressive": .24}
MULTI_SLEEVE_STOP_RISK = {"conservative": .04, "balanced": .07, "aggressive": .10}
MULTI_SLEEVE_BOUNDS = {
    "target_vol": (.18, .06, .30, "float"),
    "max_open_stop_risk": (.07, .01, .10, "float"),
    "momentum_stop_atr": (2.75, 2.5, 3.0, "float"),
    "reversion_stop_atr": (2.5, 2.5, 3.0, "float"),
    "min_hold_hours": (24, 24, 168, "int"),
}
STOP_RISK_EXEMPT = frozenset({"SGOV", "SHY"})


def open_stop_risk(symbol, quantity, mark, stop, *, multiplier=STOCK_MULTIPLIER):
    """Dollar exposure above a protective stop. Unprotected assets reserve their entire marked value.

    Only SGOV and SHY shares are exempt. Options on those funds and other defensive ETFs consume risk.
    """
    if multiplier == STOCK_MULTIPLIER and symbol in STOP_RISK_EXEMPT:
        return 0.0
    price = max(_num(mark) or 0.0, 0.0)
    return max(0.0, price - max(_num(stop) or 0.0, 0.0)) * max(_num(quantity) or 0.0, 0.0) * multiplier


def size_entry(equity, risk_pct, stop_distance, *, price, cash=None, slippage=0, multiplier=STOCK_MULTIPLIER,
               max_position_pct=DEFAULT_MAX_POSITION_PCT, held_notional=0, max_quantity=None):
    """Risk-based entry size with every cap applied. Pure; returns a dict that is safe to show and store.

    quantity = min(floor((Equity * RiskPct) / ((StopDist + Slippage) * Multiplier)),
                   floor(Cash / (Price * Multiplier)),
                   floor((Equity * MaxPositionPct - HeldNotional) / (Price * Multiplier)),
                   max_quantity)
    ``limited_by`` names the binding constraint; ``reason`` explains a zero quantity.
    """
    e, p, m, cap_pct = _dec(equity), _dec(price), _dec(multiplier), _dec(max_position_pct)
    s, slip, held = _dec(stop_distance), _dec(slippage) or Decimal(0), _dec(held_notional) or Decimal(0)
    out = {"quantity": 0, "risk_quantity": 0, "cash_quantity": None, "notional_quantity": None,
           "equity": None if e is None else str(e), "risk_pct": _num(risk_pct),
           "stop_distance": _num(stop_distance), "slippage": _num(slippage) or 0.0,
           "multiplier": int(m) if m is not None and m == m.to_integral_value() else _num(multiplier),
           "price": None if p is None else str(p), "max_position_pct": _num(max_position_pct),
           "risk_budget": None, "dollars_at_risk": "0.00", "notional": "0.00", "limited_by": None, "reason": None}
    if e is None or e <= 0:
        out["reason"] = "Portfolio equity is unavailable or not positive."
        return out
    if p is None or p <= 0 or m is None or m <= 0:
        out["reason"] = "No valid entry price."
        return out
    if s is None or s <= 0:
        out["reason"] = "No valid stop distance."
        return out
    r = _dec(risk_pct)
    if r is None or r <= 0 or r > 1:
        out["reason"] = "Risk percent must be between 0 and 100%."
        return out
    out["risk_budget"] = str((e * r).quantize(Decimal("0.01"), rounding=ROUND_FLOOR))
    unit = p * m
    caps = {"risk": position_size(e, r, s, slip, m)}
    out["risk_quantity"] = caps["risk"]
    if cash is not None:
        c = _dec(cash)
        caps["cash"] = max(0, int((c / unit).to_integral_value(rounding=ROUND_FLOOR))) if c is not None and c > 0 else 0
        out["cash_quantity"] = caps["cash"]
    if cap_pct is not None and cap_pct > 0:
        room = e * min(cap_pct, Decimal(1)) - held
        caps["notional"] = max(0, int((room / unit).to_integral_value(rounding=ROUND_FLOOR))) if room > 0 else 0
        out["notional_quantity"] = caps["notional"]
    if max_quantity is not None and int(max_quantity) > 0:
        caps["max_quantity"] = int(max_quantity)
    limited_by = min(caps, key=lambda k: (caps[k], k != "risk"))
    qty = max(0, caps[limited_by])
    out.update(quantity=qty, limited_by=limited_by,
               dollars_at_risk=str(((s + slip) * m * qty).quantize(Decimal("0.01"))),
               notional=str((unit * qty).quantize(Decimal("0.01"))))
    if not qty:
        unit_name = "contract" if m == OPTION_MULTIPLIER else "share"
        out["reason"] = {
            "risk": f"Risk budget is smaller than one {unit_name}'s stop loss.",
            "cash": f"Cash does not cover one {unit_name} at the entry price.",
            "notional": "The position already uses the maximum share of equity.",
            "max_quantity": "The quantity cap allows no units.",
        }[limited_by]
    return out


def reduce_quantity(held, fraction=DEFAULT_REDUCE_FRACTION):
    """Shares for a partial reduce: floor(held * fraction), at least 1 and never more than held."""
    try:
        h = int(held or 0)
    except (TypeError, ValueError):
        return 0
    f = _num(fraction)
    if h <= 0:
        return 0
    if f is None or f <= 0:
        f = DEFAULT_REDUCE_FRACTION
    return min(h, max(1, int(h * min(f, 1.0))))


def option_contracts(equity, risk_pct, premium, stop_pct, slippage=0):
    """Contracts for a long option whose stop is ``stop_pct`` of premium (multiplier 100)."""
    p, sp = _dec(premium), _dec(stop_pct)
    if p is None or sp is None or p <= 0 or sp <= 0 or sp > 1:
        return 0
    return position_size(equity, risk_pct, p * sp, slippage, OPTION_MULTIPLIER)


def average_true_range(highs, lows, closes, period=14):
    """Wilder ATR. None when there is not enough valid data."""
    if period <= 0 or not (len(highs) == len(lows) == len(closes)) or len(closes) < period + 1:
        return None
    ranges = []
    for i in range(1, len(closes)):
        h, l, pc = _num(highs[i]), _num(lows[i]), _num(closes[i - 1])
        if None in (h, l, pc) or h < l:
            return None
        ranges.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr = sum(ranges[:period]) / period
    for tr in ranges[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr


def atr_stop_distance(atr, multiple=1.5):
    a, k = _num(atr), _num(multiple)
    if a is None or k is None or a <= 0 or k <= 0:
        return 0.0
    return a * k


# --- 0DTE session rules ----------------------------------------------------

def _expiry_date(expiry):
    if isinstance(expiry, datetime):
        return to_eastern(expiry).date()
    if isinstance(expiry, date):
        return expiry
    return date.fromisoformat(str(expiry)[:10])


def is_zero_dte(expiry, now=None):
    return _expiry_date(expiry) == to_eastern(now).date()


def zero_dte_phase(now=None):
    """Classify the current time against the regular session's flatten window."""
    local = to_eastern(now)
    if local >= flatten_deadline(local.date()):
        return "deadline_passed"
    if local >= flatten_time(local.date()):
        return "flatten"
    return "open"


def zero_dte_entry_allowed(now=None, cutoff=ZERO_DTE_ENTRY_CUTOFF):
    local = to_eastern(now)
    bounds = session_bounds(local.date())
    return bool(bounds and bounds[0] <= local < min(flatten_time(local.date()),
                                                   datetime.combine(local.date(), cutoff, EASTERN)))


def flatten_time(expiry):
    """Aware ET datetime of the mandatory flatten start on the expiry date (DST-aware)."""
    day = _expiry_date(expiry)
    regular = datetime.combine(day, ZERO_DTE_FLATTEN_START, EASTERN)
    bounds = session_bounds(day)
    return min(regular, (bounds[1] - SESSION_FLATTEN_LEAD).astimezone(EASTERN)) if bounds else regular


def flatten_deadline(expiry):
    day = _expiry_date(expiry)
    regular = datetime.combine(day, ZERO_DTE_FLATTEN_DEADLINE, EASTERN)
    bounds = session_bounds(day)
    return min(regular, bounds[1].astimezone(EASTERN)) if bounds else regular


OPTION_EXPIRY_CUTOFF_MODES = ("day_before", "expiry_day")


def previous_trading_day(day):
    """Latest NYSE regular trading session strictly prior to ``day`` (uses exchange_calendars via session_bounds)."""
    cursor = _expiry_date(day) - timedelta(days=1)
    for _ in range(14):
        if session_bounds(cursor) is not None:
            return cursor
        cursor -= timedelta(days=1)
    return _expiry_date(day) - timedelta(days=1)


def option_time_cutoff(expiry, mode="day_before", *, now=None):
    """Aware ET datetime for mandatory pre-expiry option flatten.

    - 0DTE (``expiry == today``): ALWAYS returns today's 15:30 ET flatten (immutable invariant).
    - Multi-day (DTE > 0) with ``mode == 'day_before'``: 15:30 ET on the previous NYSE trading session
      (avoids expiry-day gamma spikes, pin risk, and exercise/assignment).
    - Multi-day (DTE > 0) with ``mode == 'expiry_day'``: 15:30 ET on the expiry date.
    """
    exp = _expiry_date(expiry)
    if now is not None and is_zero_dte(exp, now):
        return flatten_time(exp)
    if mode == "day_before":
        return flatten_time(previous_trading_day(exp))
    if mode == "expiry_day":
        return flatten_time(exp)
    raise ValueError(f"option_expiry_cutoff must be one of {', '.join(OPTION_EXPIRY_CUTOFF_MODES)}.")


def expiry_gate(expiry, now=None, cutoff=ZERO_DTE_ENTRY_CUTOFF):
    """Reject expired contracts and 0DTE entries at/after the cutoff."""
    local = to_eastern(now)
    today = local.date()
    exp = _expiry_date(expiry)
    if exp < today:
        return [Reject("expired_contract", "Contract has expired.")]
    if exp == today and not zero_dte_entry_allowed(local, cutoff):
        if not (bounds := session_bounds(today)) or local < bounds[0]:
            return [Reject("zero_dte_session_closed", "0DTE entries require a regular trading session.")]
        effective = min(flatten_time(today).time(), cutoff)
        return [Reject("zero_dte_after_cutoff", f"No new 0DTE entries at or after {effective:%H:%M} ET.")]
    return []


# --- Exit plans ------------------------------------------------------------

@dataclass(frozen=True)
class ExitPlan:
    side: str                      # "long" or "short"
    entry_price: float
    stop_loss: float
    take_profit: float | None = None
    trail_distance: float | None = None
    time_cutoff: datetime | None = None
    zero_dte: bool = False
    premium_atr: float | None = None
    max_hold_seconds: int | None = None
    breakeven_after_r: float | None = None
    flatten_on_event: bool = False
    scale_out: tuple = ()          # ((gain_pct_or_r, fraction_of_original_qty), ...) for staged option trimming
    scaled_levels_done: int = 0

    def active_stop(self, high_water):
        stop, reason = self.stop_loss, "stop_loss"
        if self.trail_distance:
            trail = high_water - self.trail_distance if self.side == "long" else high_water + self.trail_distance
            if (self.side == "long" and trail > stop) or (self.side == "short" and trail < stop):
                stop, reason = trail, "trailing_stop"
        if self.breakeven_after_r is not None and self.side == "long":
            trigger = self.entry_price + (self.entry_price - self.stop_loss) * self.breakeven_after_r
            if high_water >= trigger and stop < self.entry_price:
                stop, reason = self.entry_price, "breakeven_stop"
        elif self.scaled_levels_done > 0 and self.side == "long" and stop < self.entry_price:
            stop, reason = self.entry_price, "breakeven_stop"
        return stop, reason

    def to_dict(self):
        out = asdict(self)
        out["time_cutoff"] = self.time_cutoff.isoformat() if self.time_cutoff else None
        if self.premium_atr is None:
            for key in ("premium_atr", "max_hold_seconds", "breakeven_after_r", "flatten_on_event"):
                del out[key]
        if not self.scale_out and not self.scaled_levels_done:
            out.pop("scale_out", None)
            out.pop("scaled_levels_done", None)
        else:
            out["scale_out"] = [list(level) for level in self.scale_out]
        return out

    @classmethod
    def from_dict(cls, data):
        data = dict(data)
        if data.get("time_cutoff"):
            data["time_cutoff"] = datetime.fromisoformat(data["time_cutoff"])
        if data.get("scale_out"):
            data["scale_out"] = tuple((float(lv[0]), float(lv[1])) for lv in data["scale_out"])
        return cls(**data)


@dataclass(frozen=True)
class ExitDecision:
    action: str                    # "hold" or "exit"
    reason: str | None = None      # stop_loss, trailing_stop, take_profit, time_cutoff, zero_dte_flatten
    price: float | None = None
    high_water: float | None = None
    active_stop: float | None = None

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class OptionTrimDecision:
    """Exit or staged winner-trim decision for paper options (Prompt 99), keeping ExitDecision shape untouched."""
    action: str                    # "hold", "reduce" or "exit"
    reason: str | None = None
    price: float | None = None
    high_water: float | None = None
    active_stop: float | None = None
    reduce_quantity: int | None = None
    levels_done: int = 0

    def to_dict(self):
        return asdict(self)


def build_exit_plan(entry_price, *, side="long", stop_distance=None, stop_pct=None, take_profit=None,
                    take_profit_r=None, take_profit_pct=None, trail_distance=None, trail_pct=None,
                    time_cutoff=None, expiry=None, now=None, tick=0.01):
    """Explicit hard stop, optional take-profit and trailing stop, plus a time cutoff.

    Exactly one of stop_distance / stop_pct is required. When ``expiry`` is given the
    cutoff is the 15:30 ET flatten on the expiry date (the earlier of that and
    ``time_cutoff``).
    """
    if side not in ("long", "short"):
        raise ValueError("side must be 'long' or 'short'.")
    entry = _num(entry_price)
    if entry is None or entry <= 0:
        raise ValueError("Entry price must be positive.")
    if (stop_distance is None) == (stop_pct is None):
        raise ValueError("Give exactly one of stop_distance or stop_pct.")
    dist = _num(stop_distance) if stop_distance is not None else (_num(stop_pct) or 0) * entry
    if dist is None or dist <= 0 or (side == "long" and dist >= entry):
        raise ValueError("Stop distance must be positive and leave a positive stop price.")
    sign = 1 if side == "long" else -1
    stop = round(entry - sign * dist, 10)
    if side == "long":
        stop = max(stop, tick)
    targets = [v for v in (take_profit,
                           None if take_profit_r is None else entry + sign * dist * float(take_profit_r),
                           None if take_profit_pct is None else entry * (1 + sign * float(take_profit_pct)))
               if v is not None]
    if len(targets) > 1:
        raise ValueError("Give at most one take-profit rule.")
    tp = round(float(targets[0]), 10) if targets else None
    if tp is not None and (tp - entry) * sign <= 0:
        raise ValueError("Take-profit must be beyond the entry price.")
    if trail_distance is not None and trail_pct is not None:
        raise ValueError("Give at most one trailing rule.")
    trail = _num(trail_distance) if trail_distance is not None else (
        entry * _num(trail_pct) if trail_pct is not None and _num(trail_pct) is not None else None)
    if trail is not None and trail <= 0:
        raise ValueError("Trailing distance must be positive.")
    cutoff = to_eastern(time_cutoff) if time_cutoff is not None else None
    zero = False
    if expiry is not None:
        expiry_cut = flatten_time(expiry)
        cutoff = min(cutoff, expiry_cut) if cutoff else expiry_cut
        zero = is_zero_dte(expiry, now) if now is not None else False
    return ExitPlan(side, entry, stop, tp, trail, cutoff, zero)


def _bar_prices(bar, side):
    """(open, high, low, close) from an OHLC bar, or from a quote marked at the exit side."""
    if any(bar.get(k) is not None for k in ("high", "low")):
        o, h, l, c = (_num(bar.get(k)) for k in ("open", "high", "low", "close"))
        h = h if h is not None else c
        l = l if l is not None else c
        c = c if c is not None else (h if side == "short" else l)
        return o, h, l, c
    # Quote: longs exit at the bid, shorts at the ask (fall back to last).
    mark = _num(bar.get("bid" if side == "long" else "ask"))
    if mark is None or mark <= 0:
        mark = _num(_quote_field(bar, "last", "price", "close"))
    return None, mark, mark, mark


def _bar_time(bar):
    for key in ("timestamp", "time", "quote_time_ms", "t"):
        value = bar.get(key)
        if value is None:
            continue
        if isinstance(value, datetime):
            return value
        if isinstance(value, str) and not value.replace(".", "").isdigit():
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        return datetime.fromtimestamp(to_ms(value) / 1000, UTC)
    return None


def evaluate_exit(plan, bar, *, now=None, high_water=None):
    """Evaluate an open position against one bar or quote. Pure and deterministic.

    Order: hard/trailing stop (intrabar Low for longs, High for shorts) -> take-profit ->
    time cutoff. A bar touching both stop and target exits at the stop (conservative).
    The trailing stop uses the high-water mark from *previous* bars only; the returned
    ``high_water`` includes this bar and should be stored for the next call.
    """
    if isinstance(plan, dict):
        plan = ExitPlan.from_dict(plan)
    long = plan.side == "long"
    o, h, l, c = _bar_prices(bar, plan.side)
    if h is None or l is None:
        return ExitDecision("hold", "no_price", None, high_water, plan.stop_loss)
    prior = _num(high_water)
    if prior is None:
        prior = plan.entry_price
    stop, reason = plan.active_stop(prior)
    new_water = max(prior, h) if long else min(prior, l)
    if (long and l <= stop) or (not long and h >= stop):
        gap = o is not None and ((long and o < stop) or (not long and o > stop))
        return ExitDecision("exit", reason, o if gap else stop, new_water, stop)
    if plan.take_profit is not None and ((long and h >= plan.take_profit) or (not long and l <= plan.take_profit)):
        return ExitDecision("exit", "take_profit", plan.take_profit, new_water, stop)
    moment = now if now is not None else _bar_time(bar)
    if plan.time_cutoff is not None and moment is not None and to_ms(moment) >= to_ms(plan.time_cutoff):
        return ExitDecision("exit", "zero_dte_flatten" if plan.zero_dte else "time_cutoff", c, new_water, stop)
    return ExitDecision("hold", None, None, new_water, stop)


def evaluate_exit_with_trim(plan, bar, *, quantity: int, original_quantity: int | None = None,
                            now=None, high_water=None):
    """Evaluate stop/target/time exit plus staged winning-position trimming on multi-contract options (Prompt 99).
    Stop always takes priority over trim/target. Single-contract holdings never emit 0-qty trims and instead
    ratchet the stop to breakeven once the first gain milestone is reached."""
    if isinstance(plan, dict):
        plan = ExitPlan.from_dict(plan)
    base = evaluate_exit(plan, bar, now=now, high_water=high_water)
    if base.action == "exit" or not plan.scale_out or quantity <= 0:
        return OptionTrimDecision(base.action, base.reason, base.price, base.high_water, base.active_stop)
    long = plan.side == "long"
    _, h, l, _ = _bar_prices(bar, plan.side)
    if h is None or l is None or plan.entry_price <= 0:
        return OptionTrimDecision(base.action, base.reason, base.price, base.high_water, base.active_stop)
    orig = max(int(original_quantity or quantity), int(quantity))
    done = int(plan.scaled_levels_done or 0)
    trim_qty = 0
    new_done = done
    last_trigger = None
    for idx, (gain_pct, frac) in enumerate(plan.scale_out):
        if idx < done:
            continue
        trigger = round(plan.entry_price * (1.0 + float(gain_pct)) if long else plan.entry_price * (1.0 - float(gain_pct)), 4)
        hit = (h >= trigger) if long else (l <= trigger)
        if not hit:
            break
        new_done = idx + 1
        last_trigger = trigger
        if quantity >= 2:
            step_qty = int(floor(orig * float(frac)))
            if step_qty > 0:
                trim_qty += min(step_qty, max(0, quantity - trim_qty - 1))
    if trim_qty > 0 and trim_qty < quantity:
        return OptionTrimDecision("reduce", "scale_out", last_trigger, base.high_water, base.active_stop,
                                  reduce_quantity=trim_qty, levels_done=new_done)
    if new_done > done:
        # Single-contract or below-step size: advance level and ratchet stop symmetrically to breakeven.
        be_stop = max(base.active_stop or plan.stop_loss, plan.entry_price) if long else min(base.active_stop or plan.stop_loss, plan.entry_price)
        return OptionTrimDecision("hold", "breakeven_ratchet", None, base.high_water,
                                  be_stop, reduce_quantity=None, levels_done=new_done)
    return OptionTrimDecision(base.action, base.reason, base.price, base.high_water, base.active_stop)
