"""Validated strategy parameters shared by live paper evaluation and sweep variants.

``PARAM_FAMILIES`` is intentionally the only family table. Adding a new sweep
family requires one entry describing its registry component and bounded fields.
"""

from copy import deepcopy
import math

from . import indicators


# field -> (type, minimum, maximum, default). Bounds and ordered pairs mirror backtest.PARAM_BOUNDS and
# backtest.ORDERED_PAIRS (test_signal_param_parity enforces it), so a value the sweep scored is never clamped
# differently live.
PARAM_FAMILIES = {
    "ema_cross": {
        "component": "ema_cross",
        "aliases": ("ema", "emacross"),
        "fields": {"short": ("int", 2, 50, 9), "long": ("int", 3, 200, 21)},
        "ordered": (("short", "long"),),
    },
    "sma_cross": {
        "component": "sma_cross",
        "aliases": ("sma", "smacross"),
        "fields": {"short": ("int", 2, 50, 20), "long": ("int", 3, 200, 50)},
        "ordered": (("short", "long"),),
    },
    "macd": {
        "component": "macd",
        "aliases": (),
        "fields": {
            "fast": ("int", 2, 50, 12),
            "slow": ("int", 3, 100, 26),
            "signal": ("int", 2, 50, 9),
        },
        "ordered": (("fast", "slow"),),
    },
    "rsi": {
        "component": "rsi",
        "aliases": (),
        "fields": {
            "period": ("int", 2, 50, 14),
            "bullish": ("float", 50, 90, 55),
            "bearish": ("float", 10, 50, 45),
        },
        "ordered": (("bearish", "bullish"),),
    },
    "adx": {
        "component": "adx",
        "aliases": (),
        "fields": {"period": ("int", 2, 50, 14), "threshold": ("float", 10, 50, 22)},
        "ordered": (),
    },
    "vwap": {
        "component": "vwap",
        "aliases": (),
        "fields": {"deadband": ("float", 0, 0.01, 0)},
        "ordered": (),
    },
    "orb": {
        "component": "orb",
        "aliases": (),
        "fields": {"opening_bars": ("int", 1, 60, 15)},
        "ordered": (),
    },
    # Swing-only short-RSI mean reversion (indicators.rsi_reversion_signal). trend_sma 0 or 1 turns the
    # long-entry trend filter off.
    "rsi_reversion": {
        "component": "rsi_reversion",
        "aliases": ("rsireversion",),
        "fields": {
            "period": ("int", 2, 10, 2),
            "oversold": ("float", 1, 40, 10),
            "overbought": ("float", 60, 99, 90),
            "trend_sma": ("int", 0, 300, 200),
        },
        "ordered": (("oversold", "overbought"),),
    },
    "supertrend": {
        "component": "supertrend",
        "aliases": (),
        "fields": {"period": ("int", 5, 30, 10), "multiplier": ("float", 1.5, 5.0, 3.0)},
        "ordered": (),
    },
    "ema_pullback": {
        "component": "ema_pullback",
        "aliases": ("emapullback", "pullback"),
        "fields": {"fast": ("int", 5, 50, 12), "slow": ("int", 20, 200, 30), "rsi_period": ("int", 2, 14, 5)},
        "ordered": (("fast", "slow"),),
    },
    "nr7_breakout": {
        "component": "nr7_breakout",
        "aliases": ("nr7", "nr7breakout"),
        "fields": {"window": ("int", 4, 14, 7), "trend_ema": ("int", 10, 200, 30)},
        "ordered": (),
    },
    "rs_leader": {
        "component": "rs_leader",
        "aliases": ("rsleader", "rs"),
        "fields": {"lookback": ("int", 10, 60, 15), "trend_ema": ("int", 20, 200, 30)},
        "ordered": (),
    },
    "RSI+EMA+VWAP": {
        "component": None,
        "aliases": ("rsi+ema+vwap",),
        "fields": {},
        "ordered": (),
    },
    "EMA+MACD+ADX": {
        "component": None,
        "aliases": ("ema+macd+adx",),
        "fields": {},
        "ordered": (),
    },
    "SUPERTREND+ADX": {
        "component": None,
        "aliases": ("supertrend+adx",),
        "fields": {},
        "ordered": (),
    },
    "PULLBACK+VWAP": {
        "component": None,
        "aliases": ("pullback+vwap",),
        "fields": {},
        "ordered": (),
    },
    "NR7+ADX": {
        "component": None,
        "aliases": ("nr7+adx",),
        "fields": {},
        "ordered": (),
    },
    "RS+EMA": {
        "component": None,
        "aliases": ("rs+ema",),
        "fields": {},
        "ordered": (),
    },
}


def _key(value):
    return str(value).strip().lower().replace("-", "_").replace(" ", "")


def family_name(strategy):
    """Return the parameter-family key for a live/sweep strategy name."""
    wanted = _key(strategy)
    for family, definition in PARAM_FAMILIES.items():
        names = (family, *definition.get("aliases", ()))
        if wanted in {_key(name) for name in names}:
            return family
    raise ValueError(f"Live automation cannot apply params for {str(strategy)[:40]}.")


def _values(family, params):
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise ValueError("params must be an object.")
    nested, flat = {}, {}
    for key, value in params.items():
        if isinstance(value, dict):
            try:
                owner = family_name(key)
            except ValueError:
                owner = None
            if owner != family:
                raise ValueError(f"params for {str(key)[:40]} do not belong to the {family} strategy.")
            nested.update(value)
        else:
            flat[key] = value
    if nested and flat:
        raise ValueError("Give params either nested by strategy or flat, not both.")
    return nested or flat


def normalize(strategy, params):
    """Return a flat, default-complete, strictly validated parameter mapping.

    Both sweep-shaped input (``{"rsi": {"period": 7}}``) and flat input
    (``{"period": 7}``) are accepted. Unknown keys and out-of-range values are
    rejected rather than clamped so a live run can never silently differ from
    the scorecard that selected it.
    """
    family = family_name(strategy)
    definition = PARAM_FAMILIES[family]
    values = _values(family, params)
    fields = definition["fields"]
    unknown = sorted(set(values) - set(fields))
    if unknown:
        allowed = ", ".join(fields) or "none"
        raise ValueError(
            f"Unknown params for {family}: {', '.join(str(key)[:20] for key in unknown)}. Allowed: {allowed}."
        )
    result = {}
    for key, (kind, low, high, default) in fields.items():
        value = values.get(key, default)
        valid_number = not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
        if kind == "int":
            if not valid_number or int(value) != value:
                raise ValueError(f"params {key} must be a whole number from {low} to {high}.")
            value = int(value)
        else:
            if not valid_number:
                raise ValueError(f"params {key} must be a number from {low} to {high}.")
            value = float(value)
        if not low <= value <= high:
            label = "whole number" if kind == "int" else "number"
            raise ValueError(f"params {key} must be a {label} from {low} to {high}.")
        result[key] = value
    for lower, upper in definition.get("ordered", ()):
        if result[lower] >= result[upper]:
            raise ValueError(f"params {lower} must be smaller than {upper}.")
    return result


def to_spec(strategy, params):
    """Build an ``indicators.evaluate_strategy`` spec with component settings."""
    family = family_name(strategy)
    definition = PARAM_FAMILIES[family]
    settings = normalize(family, params)
    component = definition["component"]
    if component:
        return {
            "name": family,
            "components": [component],
            "agreement": "all_agree",
            "threshold": 1.0,
            "settings": {component: settings},
        }
    registered = next((item for item in indicators.list_strategies() if item["name"] == family), None)
    if registered is None:
        raise ValueError(f"Unknown registered strategy: {family}.")
    spec = deepcopy(registered)
    spec["settings"] = {}
    return spec
