"""Per-horizon exit profiles and a pure, deterministic bar-by-bar exit evaluator.

Shared by the backtester (strategy-lab) and the live paper exit engine. Tier 1 only: no I/O, no clock
reads, no LLM calls inside :func:`evaluate` / :func:`step`. Time enters through ``ctx["now"]``.

Contract
--------
``evaluate(profile, state, bar, ctx) -> list[ExitAction]`` returns the actions for ONE completed bar, in the
order they must be applied. The list is either ``[ExitAction("hold")]`` or zero or more ``move_stop`` /
``reduce`` actions optionally followed by exactly one ``exit``; when an ``exit`` is present it is always the
last item and closes the whole remaining quantity. ``step()`` evaluates and applies the actions, returning
``(actions, new_state)``; callers that do their own bookkeeping can use :func:`apply_actions`.

Evaluation order inside one bar (pessimistic, no look-ahead):

1. Gap at the open: an open already through the active stop exits at the OPEN (never at the stop price).
2. Intrabar stop: Low (long) / High (short) touching the active stop exits at the stop. When the same bar
   also touches a target or scale-out level, the stop wins and no partial is booked.
3. Scale-out levels (ascending R) touched by the bar book ``reduce`` actions at the level price; then the
   take-profit target exits the remainder at the target price (a favourable gap is filled at the target,
   not the better open, to stay conservative).
4. Close-of-bar exits at the bar close, in priority order: event flatten, zero-DTE flatten, session flatten,
   time cutoff, signal reversal, regime exit, max hold.
5. Stop updates for the NEXT bar (break-even, trailing, event tighten): they use this bar's extreme, but are
   never applied to this bar's own Low/High because intrabar ordering is unknown.

The active stop only ever ratchets in the trade's favour.
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal, ROUND_FLOOR
from pathlib import Path

from backend import risk

HORIZONS = ("scalp", "intraday", "swing")
HORIZON_INTERVALS = {"scalp": ("1m", "5m"), "intraday": ("15m", "1h"), "swing": ("1d",)}
FLATTEN_MODES = ("none", "session_close", "zero_dte")
EVENT_MODES = ("none", "tighten", "flatten")
EVENT_STATES = ("none", "tighten", "flatten")
GAP_POLICY = "fill_at_open"
ACTION_KINDS = ("hold", "exit", "reduce", "move_stop")
REASONS = ("stop_loss", "trailing_stop", "break_even_stop", "take_profit", "scale_out", "signal_reversal",
           "regime_exit", "event_flatten", "event_tighten", "time_cutoff", "max_hold", "session_flatten",
           "zero_dte_flatten")
MAX_GRID = 24
EVENT_CALENDAR_ENV = "INVEST_EVENT_CALENDAR"
EVENT_KINDS = ("scheduled", "earnings")
_EPS = 1e-9


def _finite(value, name, *, positive=True, allow_none=False):
    if value is None:
        if allow_none:
            return None
        raise ValueError(f"{name} is required.")
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number.")
    try:
        out = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number.") from None
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite.")
    if positive and out <= 0:
        raise ValueError(f"{name} must be positive.")
    return out


# --- Profile -----------------------------------------------------------------

@dataclass(frozen=True)
class ExitProfile:
    """Exit and stop-loss rules for one horizon. Validated on construction; immutable.

    ATR multiples are taken against the ATR known when the trade is opened (stop, target) or at the close of
    the latest completed bar (trail, event tighten). ``scale_out`` fractions are of the ORIGINAL quantity.
    """
    horizon: str
    stop_atr: float
    target_atr: float | None = None
    trail_atr: float | None = None
    breakeven_after_r: float | None = None
    scale_out: tuple = ()
    signal_reversal: bool = False
    regime_exit: bool = False
    max_hold_bars: int | None = None
    flatten: str = "session_close"
    event_exit: str = "none"
    event_tighten_atr: float = 1.0
    gap_policy: str = GAP_POLICY

    def __post_init__(self):
        levels = tuple((float(r), float(f)) for r, f in (self.scale_out or ()))
        object.__setattr__(self, "scale_out", levels)
        self.validated()

    def validated(self):
        """Return self when every field is in range, else raise ValueError."""
        if self.horizon not in _DEFAULTS:
            raise ValueError(f"horizon must be one of {tuple(_DEFAULTS)}.")
        _finite(self.stop_atr, "stop_atr")
        _finite(self.target_atr, "target_atr", allow_none=True)
        _finite(self.trail_atr, "trail_atr", allow_none=True)
        _finite(self.breakeven_after_r, "breakeven_after_r", allow_none=True)
        _finite(self.event_tighten_atr, "event_tighten_atr")
        total, last_r = 0.0, 0.0
        for r, frac in self.scale_out:
            _finite(r, "scale_out r_multiple")
            _finite(frac, "scale_out fraction")
            if frac > 1:
                raise ValueError("scale_out fraction must be at most 1.")
            if r <= last_r:
                raise ValueError("scale_out levels must be strictly increasing in R.")
            last_r, total = r, total + frac
        if total > 1 + _EPS:
            raise ValueError("scale_out fractions must sum to at most 1.")
        if self.max_hold_bars is not None:
            if isinstance(self.max_hold_bars, bool) or not isinstance(self.max_hold_bars, int) or self.max_hold_bars < 1:
                raise ValueError("max_hold_bars must be a positive integer.")
        for name in ("signal_reversal", "regime_exit"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be true or false.")
        if self.flatten not in FLATTEN_MODES:
            raise ValueError(f"flatten must be one of {FLATTEN_MODES}.")
        if self.event_exit not in EVENT_MODES:
            raise ValueError(f"event_exit must be one of {EVENT_MODES}.")
        if self.gap_policy != GAP_POLICY:
            raise ValueError("gap_policy is fixed to fill_at_open.")
        return self

    def to_dict(self):
        out = asdict(self)
        out["scale_out"] = [list(level) for level in self.scale_out]
        return out

    @classmethod
    def from_dict(cls, data):
        if isinstance(data, ExitProfile):
            return data
        if isinstance(data, str):
            data = json.loads(data)
        if not isinstance(data, dict):
            raise ValueError("Exit profile must be an object.")
        known = {f for f in cls.__dataclass_fields__}
        unknown = set(data) - known
        if unknown:
            raise ValueError(f"Unknown exit profile fields: {sorted(unknown)}.")
        values = dict(data)
        if values.get("max_hold_bars") is not None and isinstance(values["max_hold_bars"], float) \
                and values["max_hold_bars"].is_integer():
            values["max_hold_bars"] = int(values["max_hold_bars"])
        try:
            return cls(**values)
        except TypeError as exc:
            raise ValueError(str(exc)) from None


_DEFAULTS = {
    "scalp": dict(stop_atr=1.0, target_atr=1.5, trail_atr=None, breakeven_after_r=1.0, scale_out=(),
                  signal_reversal=False, regime_exit=False, max_hold_bars=12, flatten="session_close",
                  event_exit="flatten", event_tighten_atr=0.5),
    "intraday": dict(stop_atr=1.5, target_atr=None, trail_atr=2.0, breakeven_after_r=1.0, scale_out=(),
                     signal_reversal=True, regime_exit=True, max_hold_bars=None, flatten="session_close",
                     event_exit="flatten", event_tighten_atr=1.0),
    "swing": dict(stop_atr=2.5, target_atr=None, trail_atr=3.0, breakeven_after_r=1.5, scale_out=((2.0, 0.5),),
                  signal_reversal=True, regime_exit=False, max_hold_bars=20, flatten="none",
                  event_exit="tighten", event_tighten_atr=1.0),
    "multi_sleeve": dict(stop_atr=2.75, trail_atr=3.0, breakeven_after_r=1.5, scale_out=((2.5, .33),),
                         flatten="none", event_exit="flatten"),
}

# Paper-mode default profiles with staged winning-position trimming (Prompt 99), keeping _DEFAULTS LIVE-compatible.
_PAPER_TRIM_DEFAULTS = {
    "scalp": dict(stop_atr=1.0, target_atr=3.0, trail_atr=1.0, breakeven_after_r=1.0,
                  scale_out=((1.0, 0.40), (1.75, 0.35)),
                  signal_reversal=False, regime_exit=False, max_hold_bars=12, flatten="session_close",
                  event_exit="flatten", event_tighten_atr=0.5),
    "intraday": dict(stop_atr=1.5, target_atr=None, trail_atr=2.0, breakeven_after_r=1.0,
                     scale_out=((1.0, 0.35), (2.0, 0.35)),
                     signal_reversal=True, regime_exit=True, max_hold_bars=None, flatten="session_close",
                     event_exit="flatten", event_tighten_atr=1.0),
    "swing": dict(stop_atr=2.5, target_atr=None, trail_atr=2.5, breakeven_after_r=1.25,
                  scale_out=((1.5, 0.30), (2.5, 0.35)),
                  signal_reversal=True, regime_exit=False, max_hold_bars=20, flatten="none",
                  event_exit="tighten", event_tighten_atr=1.0),
    "multi_sleeve": dict(stop_atr=2.75, trail_atr=3.0, breakeven_after_r=1.5,
                         scale_out=((2.5, .33), (4.0, .33)),
                         flatten="none", event_exit="flatten"),
}


def paper_default_profile(horizon):
    """Paper-automation default profile with staged winning-position trimming (never alters LIVE qualification)."""
    if horizon not in _PAPER_TRIM_DEFAULTS:
        raise ValueError(f"horizon must be one of {tuple(_PAPER_TRIM_DEFAULTS)}.")
    return ExitProfile(horizon=horizon, **_PAPER_TRIM_DEFAULTS[horizon])

# Named winning-position trimming presets (Prompt 99) selectable per run or experiment.
TRIM_PRESETS = {
    "balanced_runner": dict(scale_out=((1.0, 0.35), (2.0, 0.35)), breakeven_after_r=1.0, target_atr=None),
    "conservative_lock": dict(scale_out=((0.75, 0.45), (1.35, 0.35)), breakeven_after_r=0.75, target_atr=None),
    "aggressive_runner": dict(scale_out=((1.5, 0.25), (3.0, 0.30)), breakeven_after_r=1.25, target_atr=None),
    "fixed_tp": dict(scale_out=(), target_atr=2.0, trail_atr=None, breakeven_after_r=None),
}


def apply_trim_preset(profile, preset):
    """Return a validated ExitProfile adjusted with a named winner-trimming preset (or unchanged if None)."""
    profile = ExitProfile.from_dict(profile)
    if not preset:
        return profile
    key = str(preset).strip().lower()
    if key not in TRIM_PRESETS:
        raise ValueError(f"Unknown trim preset '{preset}'. Allowed: {', '.join(TRIM_PRESETS)}.")
    patch = dict(TRIM_PRESETS[key])
    if key != "fixed_tp" and profile.trail_atr is None:
        patch["trail_atr"] = round(max(1.0, profile.stop_atr * 0.9), 3)
    return replace(profile, **patch).validated()

_GRIDS = {
    "scalp": [dict(stop_atr=s, target_atr=t, max_hold_bars=m)
              for s in (0.75, 1.0, 1.5) for t in (1.0, 1.5, 2.0) for m in (6, 12)],
    "intraday": [dict(stop_atr=s, trail_atr=t, breakeven_after_r=b)
                 for s in (1.0, 1.5, 2.0) for t in (1.5, 2.0, 3.0) for b in (None, 1.0)],
    "swing": [dict(stop_atr=s, trail_atr=t, scale_out=so)
              for s in (2.0, 2.5, 3.0) for t in (2.5, 3.0, 4.0) for so in ((), ((2.0, 0.5),))],
}


def default_profile(horizon):
    if horizon not in _DEFAULTS:
        raise ValueError(f"horizon must be one of {tuple(_DEFAULTS)}.")
    return ExitProfile(horizon=horizon, **_DEFAULTS[horizon])


def profile_grid(horizon):
    """Bounded (<= 24) list of distinct profiles around the default, default first."""
    base = default_profile(horizon)
    out, seen = [base], {base}
    for change in _GRIDS.get(horizon, ()):
        candidate = replace(base, **change)
        if candidate not in seen:
            seen.add(candidate)
            out.append(candidate)
    return out[:MAX_GRID]


def horizon_for_interval(interval):
    for horizon, intervals in HORIZON_INTERVALS.items():
        if interval in intervals:
            return horizon
    return None


# --- State, context, actions --------------------------------------------------

@dataclass(frozen=True)
class ExitState:
    side: str                              # "long" or "short"
    entry_price: float
    quantity: float                        # original quantity
    remaining_quantity: float
    initial_risk_per_unit: float           # |entry - initial stop|
    stop: float                            # active stop
    high_water: float                      # best price since entry in the trade's favour
    bars_held: int = 0                     # completed bars evaluated since entry
    scaled_levels_done: int = 0            # count of scale_out levels already booked (in ascending order)
    breakeven_done: bool = False
    target: float | None = None            # absolute take-profit price, fixed at entry
    stop_reason: str = "stop_loss"         # exit reason when the active stop fills

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data):
        return data if isinstance(data, ExitState) else cls(**data)


@dataclass(frozen=True)
class ExitContext:
    now: datetime | None = None
    atr: float | None = None
    signal_flipped: bool = False
    regime_ok: bool | None = None          # None: unknown, never forces an exit
    adx: float | None = None               # used when regime_ok is None and adx_min is given
    adx_min: float | None = None
    event: str = "none"                    # "none" | "tighten" | "flatten" (see event_state)
    session_close: datetime | None = None
    time_cutoff: datetime | None = None
    cost_allowance_per_unit: float = 0.0   # round-trip costs per unit added to the break-even stop
    min_hold_until: datetime | str | None = None

    @classmethod
    def of(cls, ctx):
        if ctx is None:
            return cls()
        if isinstance(ctx, ExitContext):
            return ctx
        known = cls.__dataclass_fields__
        return cls(**{k: v for k, v in dict(ctx).items() if k in known})


@dataclass(frozen=True)
class ExitAction:
    kind: str = "hold"                     # hold | exit | reduce | move_stop
    reason: str | None = None
    price: float | None = None             # fill price for exit/reduce
    fraction: float | None = None          # reduce: configured fraction of the original quantity
    quantity: float | None = None          # exit/reduce: exact units to close
    new_stop: float | None = None          # move_stop

    def to_dict(self):
        return asdict(self)


HOLD = ExitAction("hold")


def _sign(side):
    if side not in ("long", "short"):
        raise ValueError("side must be 'long' or 'short'.")
    return 1 if side == "long" else -1


def _tighter(side, candidate, stop):
    return candidate > stop + _EPS if side == "long" else candidate < stop - _EPS


def _clamp_stop(side, price):
    return max(price, 0.01) if side == "long" else price


def open_state(profile, side, entry_price, quantity, atr):
    """Initial ExitState: ATR stop via risk.atr_stop_distance (shared with sizing) and an optional target."""
    profile = ExitProfile.from_dict(profile)
    sign = _sign(side)
    entry = _finite(entry_price, "entry_price")
    qty = _finite(quantity, "quantity")
    dist = risk.atr_stop_distance(atr, profile.stop_atr)
    if dist <= 0:
        raise ValueError("ATR must be positive to place an ATR stop.")
    if side == "long" and dist >= entry:
        raise ValueError("ATR stop would be at or below zero.")
    stop = _clamp_stop(side, round(entry - sign * dist, 10))
    target = None
    if profile.target_atr is not None:
        target = round(entry + sign * float(atr) * profile.target_atr, 10)
        if target <= 0:
            raise ValueError("Target would be at or below zero.")
    return ExitState(side, entry, qty, qty, abs(entry - stop), stop, entry, 0, 0, False, target)


def _reduce_units(state, fraction, remaining):
    raw = Decimal(str(state.quantity)) * Decimal(str(fraction))
    if float(state.quantity).is_integer():
        units = raw.to_integral_value(rounding=ROUND_FLOOR)
    else:
        units = raw.quantize(Decimal("0.000001"), rounding=ROUND_FLOOR)
    return float(min(units, Decimal(str(remaining))))


def _ohlc(bar):
    values = [risk._num(bar.get(k)) for k in ("open", "high", "low", "close")]
    o, h, l, c = values
    if c is None:
        c = o
    h = h if h is not None else c
    l = l if l is not None else c
    if h is None or l is None:
        raise ValueError("Bar needs at least a close.")
    return o, h, l, c


def zero_dte_flatten_time(now):
    return risk.flatten_time(risk.to_eastern(now).date())


def _regime_dead(profile, ctx):
    if not profile.regime_exit:
        return False
    if ctx.regime_ok is not None:
        return ctx.regime_ok is False
    adx, floor = risk._num(ctx.adx), risk._num(ctx.adx_min)
    return adx is not None and floor is not None and adx < floor


def regime_ok(label):
    """Missing ADX cannot declare a range or force an exit."""
    return {"trend": True, "range": False}.get(label)


def signal_exit_reason(profile, ctx):
    if not signal_exit_allowed(ctx.now, ctx.min_hold_until):
        return None
    if profile.signal_reversal and ctx.signal_flipped:
        return "signal_reversal"
    if _regime_dead(profile, ctx):
        return "regime_exit"
    return None


def signal_exit_allowed(now, min_hold_until):
    """The minimum hold applies only to exits driven by a change in signal or regime."""
    return min_hold_until is None or (now is not None and _aware(now) >= _aware(min_hold_until))


def _close_reason(profile, state, ctx):
    if profile.event_exit == "flatten" and ctx.event == "flatten":
        return "event_flatten"
    now = ctx.now
    if now is not None:
        if profile.flatten == "zero_dte" and risk.to_ms(now) >= risk.to_ms(zero_dte_flatten_time(now)):
            return "zero_dte_flatten"
        if profile.flatten in ("session_close", "zero_dte") and ctx.session_close is not None \
                and risk.to_ms(now) >= risk.to_ms(ctx.session_close):
            return "session_flatten"
        if ctx.time_cutoff is not None and risk.to_ms(now) >= risk.to_ms(ctx.time_cutoff):
            return "time_cutoff"
    if signal_reason := signal_exit_reason(profile, ctx):
        return signal_reason
    if profile.max_hold_bars is not None and state.bars_held + 1 >= profile.max_hold_bars:
        return "max_hold"
    return None


def evaluate(profile, state, bar, ctx=None):
    """Exit actions for one completed bar, in application order. See the module docstring."""
    profile = ExitProfile.from_dict(profile)
    state = ExitState.from_dict(state)
    ctx = ExitContext.of(ctx)
    if ctx.event not in EVENT_STATES:
        raise ValueError(f"ctx.event must be one of {EVENT_STATES}.")
    if state.remaining_quantity <= 0:
        return [HOLD]
    side, sign = state.side, _sign(state.side)
    long = side == "long"
    o, h, l, c = _ohlc(bar)
    remaining = state.remaining_quantity
    stop = state.stop
    stop_reason = state.stop_reason

    # 1-2. Gap through the stop fills at the open; otherwise an intrabar touch fills at the stop.
    if o is not None and ((long and o <= stop) or (not long and o >= stop)):
        return [ExitAction("exit", stop_reason, o, quantity=remaining)]
    if (long and l <= stop) or (not long and h >= stop):
        return [ExitAction("exit", stop_reason, stop, quantity=remaining)]

    actions = []
    # 3. Scale-out levels, then the take-profit target.
    favourable = h if long else l
    done = state.scaled_levels_done
    risk_unit = state.initial_risk_per_unit
    for index, (r_multiple, fraction) in enumerate(profile.scale_out):
        if index < done:
            continue
        level = round(state.entry_price + sign * r_multiple * risk_unit, 10)
        if risk_unit <= 0 or (long and favourable < level) or (not long and favourable > level):
            break
        units = _reduce_units(state, fraction, remaining)
        # When the configured fractions reach 100% the final level closes the exact remainder (no stranded unit).
        if units >= remaining - _EPS or sum(f for _, f in profile.scale_out[:index + 1]) >= 1 - _EPS:
            return actions + [ExitAction("exit", "scale_out", level, fraction, remaining)]
        actions.append(ExitAction("reduce", "scale_out", level, fraction, units))
        remaining = remaining - units
    if state.target is not None and ((long and h >= state.target) or (not long and l <= state.target)):
        return actions + [ExitAction("exit", "take_profit", state.target, quantity=remaining)]

    # 4. Close-of-bar exits.
    reason = _close_reason(profile, state, ctx)
    if reason:
        return actions + [ExitAction("exit", reason, c, quantity=remaining)]

    # 5. Stop updates for the next bar.
    water = max(state.high_water, h) if long else min(state.high_water, l)
    candidates = []
    if profile.breakeven_after_r is not None and not state.breakeven_done and risk_unit > 0 \
            and (water - state.entry_price) * sign >= profile.breakeven_after_r * risk_unit - _EPS:
        be = state.entry_price + sign * max(float(ctx.cost_allowance_per_unit or 0), 0.0)
        candidates.append((be, "break_even_stop"))
    atr = risk._num(ctx.atr)
    if profile.trail_atr is not None and atr and atr > 0:
        candidates.append((water - sign * profile.trail_atr * atr, "trailing_stop"))
    if profile.event_exit in ("tighten", "flatten") and ctx.event in ("tighten", "flatten") and atr and atr > 0:
        candidates.append((c - sign * profile.event_tighten_atr * atr, "event_tighten"))
    valid = []
    for price, why in candidates:
        price = _clamp_stop(side, round(price, 10))
        # Never place a stop at or through the current close: it would not be a valid resting stop.
        if (long and price >= c) or (not long and price <= c):
            continue
        valid.append((price, why))
    best = None
    for price, why in valid:
        if _tighter(side, price, stop if best is None else best[0]):
            best = (price, why)
    breakeven = next((price for price, why in valid if why == "break_even_stop"), None)
    if breakeven is not None and (best is None or best[1] != "break_even_stop"):
        # Break-even reached but another stop is at least as tight: record it as done, keep the tighter stop.
        actions.append(ExitAction("move_stop", "break_even_stop", new_stop=breakeven if _tighter(side, breakeven, stop)
                                  else stop))
    if best is not None:
        actions.append(ExitAction("move_stop", best[1], new_stop=best[0]))
    return actions or [HOLD]


def apply_actions(profile, state, bar, actions):
    """New ExitState after one bar's actions (bars_held, high water, stop, quantities)."""
    profile = ExitProfile.from_dict(profile)
    state = ExitState.from_dict(state)
    long = state.side == "long"
    _, h, l, _ = _ohlc(bar)
    water = max(state.high_water, h) if long else min(state.high_water, l)
    values = {"bars_held": state.bars_held + 1, "high_water": water}
    remaining, done, stop, be = state.remaining_quantity, state.scaled_levels_done, state.stop, state.breakeven_done
    why = state.stop_reason
    for action in actions:
        if action.kind == "reduce":
            remaining = remaining - action.quantity
            done += 1
        elif action.kind == "exit":
            remaining = 0.0
            if action.reason == "scale_out":
                done += 1
        elif action.kind == "move_stop":
            if action.reason == "break_even_stop":
                be = True
            if _tighter(state.side, action.new_stop, stop):
                stop, why = action.new_stop, action.reason
    if remaining < 0:
        raise ValueError("Exit bookkeeping would make remaining quantity negative.")
    values.update(remaining_quantity=round(remaining, 9), scaled_levels_done=done, stop=stop,
                  breakeven_done=be, stop_reason=why)
    return replace(state, **values)


def step(profile, state, bar, ctx=None):
    """Evaluate and apply one bar: ``(actions, new_state)``."""
    actions = evaluate(profile, state, bar, ctx)
    return actions, apply_actions(profile, state, bar, actions)


# --- Event calendar --------------------------------------------------------------

def _aware(value):
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError("Event times must include a timezone.")
    return moment


def normalize_calendar(entries):
    """Validated list of {start, end, kind, symbol, label} with aware datetimes."""
    out = []
    for entry in entries or ():
        if not isinstance(entry, dict):
            raise ValueError("Each event must be an object.")
        start, end = _aware(entry["start"]), _aware(entry["end"])
        if end < start:
            raise ValueError("Event end must not precede its start.")
        kind = entry.get("kind")
        if kind not in EVENT_KINDS:
            raise ValueError(f"Event kind must be one of {EVENT_KINDS}.")
        symbol = str(entry.get("symbol") or "*").upper()
        out.append({"start": start, "end": end, "kind": kind, "symbol": symbol, "label": str(entry.get("label") or "")})
    return out


def load_event_calendar(source=None, *, environ=None):
    """Event calendar from a settings list/dict or the JSON file named by INVEST_EVENT_CALENDAR. Empty by default.

    Local file only, no network. A dict source may hold the list under ``"events"``.
    """
    if source is None:
        path = (environ if environ is not None else os.environ).get(EVENT_CALENDAR_ENV, "").strip()
        if not path:
            return []
        source = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(source, dict):
        source = source.get("events", [])
    return normalize_calendar(source)


def event_state(now, symbol, calendar, news_material=False):
    """'flatten' while a scheduled or matching earnings event window covers ``now``; 'tighten' when the Tier 2
    news judge marked news material; otherwise 'none'."""
    moment = _aware(now)
    sym = str(symbol or "").upper()
    for entry in calendar or ():
        entry = entry if isinstance(entry.get("start"), datetime) else normalize_calendar([entry])[0]
        if entry["symbol"] not in ("*", sym):
            continue
        if entry["start"] <= moment <= entry["end"]:
            return "flatten"
    return "tighten" if news_material else "none"


# --- Risk-level exit shaping & bounded AI profit-target adjustments --------------

def risk_adjusted_profile(profile, level):
    """Shape an ExitProfile for conservative/balanced/aggressive within hard limits.

    Balanced and aggressive return the profile unchanged: aggressive only risks more per entry. Conservative locks
    in profit earlier (lower breakeven R, tighter trail/target). No level widens hard stops or loosens the flatten
    and max-hold safeguards.
    """
    profile = ExitProfile.from_dict(profile)
    rp = risk.risk_profile(level)
    if rp.level == "balanced":
        return profile
    changes = {}
    if profile.breakeven_after_r is not None:
        changes["breakeven_after_r"] = round(max(0.25, profile.breakeven_after_r * rp.breakeven_r_scale), 4)
    if profile.trail_atr is not None:
        changes["trail_atr"] = round(max(0.25, profile.trail_atr * rp.trail_atr_scale), 4)
    if profile.target_atr is not None:
        changes["target_atr"] = round(max(0.5, profile.target_atr * rp.target_atr_scale), 4)
    return replace(profile, **changes).validated() if changes else profile


@dataclass(frozen=True)
class TargetAdjustmentPolicy:
    """Hard Python bounds on AI-recommended profit-target adjustments.

    Stops, loss limits and mandatory time/0DTE/session exits are completely outside this policy
    and can never be loosened or postponed by an AI recommendation.
    """
    max_step_atr: float = 0.75
    max_cumulative_away_atr: float = 1.0
    max_cumulative_closer_atr: float = 1.5
    max_adjustments: int = 3
    max_outward_adjustments: int = 1
    min_cooldown_seconds: int = 600
    near_target_lock_fraction: float = 0.80
    min_change_abs: float = 0.01

    def to_dict(self):
        return asdict(self)


TARGET_ADJUSTMENT_POLICIES = {
    "scalp": TargetAdjustmentPolicy(
        max_step_atr=0.50,
        max_cumulative_away_atr=0.75,
        max_cumulative_closer_atr=1.0,
        max_adjustments=2,
        max_outward_adjustments=1,
        min_cooldown_seconds=180,
        near_target_lock_fraction=0.75,
    ),
    "intraday": TargetAdjustmentPolicy(
        max_step_atr=0.75,
        max_cumulative_away_atr=1.0,
        max_cumulative_closer_atr=1.5,
        max_adjustments=3,
        max_outward_adjustments=1,
        min_cooldown_seconds=600,
        near_target_lock_fraction=0.80,
    ),
    "swing": TargetAdjustmentPolicy(
        max_step_atr=1.0,
        max_cumulative_away_atr=1.5,
        max_cumulative_closer_atr=2.0,
        max_adjustments=3,
        max_outward_adjustments=1,
        min_cooldown_seconds=3600,
        near_target_lock_fraction=0.80,
    ),
}


def target_adjustment_policy(horizon=None):
    return TARGET_ADJUSTMENT_POLICIES.get(str(horizon or "intraday").lower(), TARGET_ADJUSTMENT_POLICIES["intraday"])


def apply_target_adjustment(*, entry_price, current_target, proposed_target, current_price, atr=None,
                            initial_risk_per_unit=None, side="long", rationale="", now=None, history=(),
                            policy=None, horizon="intraday", cost_allowance=0.0, provider=None, model=None):
    """Validate and bound one AI-recommended profit-target adjustment in pure Python.

    Enforces:
    * single-step magnitude cap (``max_step_atr``),
    * cumulative outward and inward caps relative to the position's initial target,
    * total adjustment count cap (``max_adjustments``) and cooldown (``min_cooldown_seconds``),
    * anti-goalpost-moving rules: at most ``max_outward_adjustments`` outward move, and never move a
      target further away once price has covered ``near_target_lock_fraction`` of the gain to target,
    * executable profit floor: long target stays strictly above ``max(entry + cost, current_price + 0.01)``
      (symmetric for short).

    Never modifies stops, loss limits or mandatory exits. Returns an audit record dict with
    ``applied`` (bool), ``old_target``, ``new_target``, ``initial_target``, ``direction``,
    ``clamped`` (bool), ``reason`` and ``rationale``.
    """
    moment = _aware(now or datetime.now(UTC))
    policy = policy or target_adjustment_policy(horizon)
    rationale_clean = str(rationale or "").strip()[:300]
    history = list(history or ())
    entry = _finite(entry_price, "entry_price")
    price = _finite(current_price, "current_price")
    if side not in ("long", "short"):
        raise ValueError("side must be 'long' or 'short'.")
    sign = 1.0 if side == "long" else -1.0

    def reject(code, message, *, old=current_target, initial=None, direction=None):
        return {
            "applied": False, "code": code, "reason": message, "at": moment.isoformat(),
            "old_target": old, "new_target": old,
            "initial_target": initial if initial is not None else old,
            "proposed_target": proposed_target if isinstance(proposed_target, (int, float)) and not isinstance(proposed_target, bool) and math.isfinite(proposed_target) else None,
            "direction": direction, "clamped": False, "rationale": rationale_clean,
            "provider": provider, "model": model,
        }

    if current_target is None or isinstance(current_target, bool) or not isinstance(current_target, (int, float)) or not math.isfinite(current_target):
        return reject("no_target", "Position has no active profit target to adjust.")
    old = float(current_target)
    initial = next((float(item["initial_target"]) for item in history
                    if isinstance(item, dict) and item.get("initial_target") is not None), old)

    if proposed_target is None or isinstance(proposed_target, bool) or not isinstance(proposed_target, (int, float)) or not math.isfinite(proposed_target) or proposed_target <= 0:
        return reject("invalid_target", "Proposed profit target must be a finite positive price.", old=old, initial=initial)
    proposed = float(proposed_target)

    # Scale unit: prefer ATR, else initial risk, else half the initial target distance (always positive).
    unit = None
    for candidate in (atr, initial_risk_per_unit, abs(initial - entry) * 0.5):
        if candidate is not None and not isinstance(candidate, bool) and isinstance(candidate, (int, float)) and math.isfinite(candidate) and candidate > 0:
            unit = float(candidate)
            break
    if unit is None:
        return reject("no_scale_unit", "No volatility or risk unit available to bound the target adjustment.",
                      old=old, initial=initial)

    applied_history = [item for item in history if isinstance(item, dict) and item.get("applied")]
    if len(applied_history) >= policy.max_adjustments:
        return reject("max_adjustments_reached",
                      f"Position reached the maximum of {policy.max_adjustments} target adjustments.",
                      old=old, initial=initial)

    if applied_history:
        last_at = applied_history[-1].get("at")
        if last_at:
            elapsed = (moment - _aware(last_at)).total_seconds()
            if elapsed < policy.min_cooldown_seconds:
                wait_s = int(math.ceil(policy.min_cooldown_seconds - elapsed))
                return reject("cooldown_active",
                              f"Target adjustment cooldown active ({wait_s}s remaining).",
                              old=old, initial=initial)

    delta_signed = sign * (proposed - old)
    if abs(delta_signed) < policy.min_change_abs:
        return reject("no_material_change", "Proposed target is too close to the current target.",
                      old=old, initial=initial)
    intended_direction = "extend" if delta_signed > 0 else "tighten"

    # Clamp single-step magnitude and cumulative excursion relative to initial_target.
    step_cap = policy.max_step_atr * unit
    clamped_delta = max(-step_cap, min(step_cap, delta_signed))
    candidate_target = old + sign * clamped_delta

    max_outward = initial + sign * policy.max_cumulative_away_atr * unit
    max_inward = initial - sign * policy.max_cumulative_closer_atr * unit
    cost = max(0.0, float(cost_allowance or 0.0))
    # Executable profit floor: keep target strictly profitable above entry+cost and strictly beyond current price.
    profit_floor = max(entry + cost + 0.01, price + max(0.01, cost)) if side == "long" else \
        min(entry - cost - 0.01, price - max(0.01, cost))

    if side == "long":
        lo = max(max_inward, profit_floor)
        hi = max_outward
        if lo > hi:
            return reject("bounds_collapsed", "Current price or cumulative bounds leave no valid target adjustment.",
                          old=old, initial=initial, direction=intended_direction)
        bounded = min(max(candidate_target, lo), hi)
    else:
        lo = max(0.01, max_outward)
        hi = min(max_inward, profit_floor)
        if lo > hi:
            return reject("bounds_collapsed", "Current price or cumulative bounds leave no valid target adjustment.",
                          old=old, initial=initial, direction=intended_direction)
        bounded = min(max(candidate_target, lo), hi)

    bounded = round(bounded, 4)
    final_delta = sign * (bounded - old)
    if abs(final_delta) < policy.min_change_abs:
        return reject("clamped_no_change", "Bounded target leaves no material change after Python caps.",
                      old=old, initial=initial, direction=intended_direction)

    direction = "extend" if final_delta > 0 else "tighten"
    if direction != intended_direction:
        return reject(
            "direction_reversed",
            "Clamping to executable bounds would reverse the proposed target direction; keeping current target.",
            old=old, initial=initial, direction=intended_direction,
        )

    if abs(final_delta) > step_cap + 1e-6:
        return reject(
            "step_limit_exceeded",
            "Final bounded target exceeds the single-step ATR limit.",
            old=old, initial=initial, direction=direction,
        )

    cum_away = sign * (bounded - initial)
    cum_closer = sign * (initial - bounded)
    if cum_away > policy.max_cumulative_away_atr * unit + 1e-6 or cum_closer > policy.max_cumulative_closer_atr * unit + 1e-6:
        return reject(
            "cumulative_limit_exceeded",
            "Final bounded target exceeds cumulative target adjustment limits.",
            old=old, initial=initial, direction=direction,
        )

    if direction == "extend":
        outward_done = sum(1 for item in applied_history if item.get("direction") == "extend")
        if outward_done >= policy.max_outward_adjustments:
            return reject("outward_limit_reached",
                          "Outward target extension limit reached; refusing to move target further away.",
                          old=old, initial=initial, direction=direction)
        dist_to_target = sign * (old - entry)
        progress = sign * (price - entry)
        if dist_to_target > 0 and progress >= dist_to_target * policy.near_target_lock_fraction:
            return reject("near_achievable_gain",
                          "Price is already near the existing target; refusing to move target away from achievable gains.",
                          old=old, initial=initial, direction=direction)

    clamped = abs(bounded - proposed) > 1e-6
    return {
        "applied": True, "code": "applied",
        "reason": f"Target {'extended' if direction == 'extend' else 'tightened'} from {old:.4f} to {bounded:.4f}"
                  + (" (clamped to Python bounds)." if clamped else "."),
        "at": moment.isoformat(), "old_target": old, "new_target": bounded,
        "initial_target": initial, "proposed_target": round(proposed, 4),
        "direction": direction, "clamped": clamped, "rationale": rationale_clean,
        "provider": provider, "model": model,
    }
