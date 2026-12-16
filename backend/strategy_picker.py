"""Tier 2 strategy picker for backtests: a reasoning model plans, the engine executes.

The model sees only data from before the backtest start (walk-forward): anonymized summary
statistics, regime and volatility features, and in-sample scores from a deterministic grid
of registry strategies. It returns a structured plan (ranked candidates, parameters, a
regime-to-strategy schedule, risk and stop/target multiples, rationale). The plan is
validated and clamped against the registry and bounds; on any failure or a missing key the
best deterministic in-sample candidate is used instead. The bar loop in backtest.py then
runs the plan with zero model calls.
"""

import asyncio
from datetime import UTC, timedelta
import json
import logging
import math
import re
import time

from .backtest import (
    PARAM_BOUNDS, REGIMES, RISK_BOUNDS, atr_series, clamp_settings, load_bars, regime_series,
    resolve_strategy, run_engine,
)
from .indicators import list_signals, list_strategies
from .settings import setting

log = logging.getLogger(__name__)

MODEL_SETTING = "BULLWARD_REASONING_MODEL"
MODEL_TIMEOUT_SECONDS = 90
MODEL_CACHE_SECONDS = 6 * 3600
MIN_TRAINING_BARS = 60
MAX_CANDIDATES = 5
MAX_TEXT = 1200
_model_cache = {"id": None, "at": 0.0}

# Deterministic in-sample grid: registry strategies with a default and a slower/faster variant.
GRID = (
    ("RSI+EMA+VWAP", {}),
    ("RSI+EMA+VWAP", {"ema_cross": {"short": 12, "long": 34}, "rsi": {"period": 21}}),
    ("MACD+RSI", {}),
    ("MACD+RSI", {"macd": {"fast": 8, "slow": 21, "signal": 5}}),
    ("ORB+VWAP", {}),
    ("ORB+VWAP", {"orb": {"opening_bars": 30}}),
    ("RSI+ADX", {}),
    ("RSI+ADX", {"adx": {"threshold": 28}}),
    ("ema_cross", {}),
    ("ema_cross", {"ema_cross": {"short": 20, "long": 50}}),
    ("macd", {}),
    ("rsi", {}),
    ("vwap", {"vwap": {"deadband": 0.001}}),
    ("orb", {}),
    ("adx", {}),
)

PLAN_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["candidates", "regime_schedule", "risk", "rationale"],
    "properties": {
        "candidates": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["strategy", "parameters", "rationale"],
            "properties": {
                "strategy": {"type": "string"},
                "parameters": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["component", "name", "value"],
                    "properties": {"component": {"type": "string"}, "name": {"type": "string"},
                                   "value": {"type": "number"}}}},
                "rationale": {"type": "string"},
            }}},
        "regime_schedule": {"type": "object", "additionalProperties": False, "required": list(REGIMES),
                            "properties": {regime: {"type": "string"} for regime in REGIMES}},
        "risk": {"type": "object", "additionalProperties": False, "required": list(RISK_BOUNDS),
                 "properties": {key: {"type": "number"} for key in RISK_BOUNDS}},
        "rationale": {"type": "string"},
    },
}

INSTRUCTIONS = """You configure an intraday backtest for a paper-trading research tool.
You only see data from BEFORE the test window. Symbols and dates are anonymized on purpose;
do not guess them or use outside knowledge of later prices.
Choose up to 5 ranked candidate strategies ONLY from `allowed_strategies`, with parameters
inside `parameter_bounds` (component -> parameter -> min/max). Prefer robust settings over the
single best in-sample score, penalize few trades, high cost drag and deep drawdowns, and use
the regime features. `regime_schedule` maps the ADX regime ("trend", "range") to one of your
candidate strategies or "flat" (no new entries). `risk` must respect `risk_bounds`.
Explain briefly in plain language. Output must match the JSON schema."""


# ---------------------------------------------------------------------------
# Walk-forward training snapshot (deterministic, pre-start data only).

def training_window(request):
    start = request.start.astimezone(UTC)
    lookback = timedelta(days=math.ceil(request.train_days * 7 / 5) + 4)
    return start - lookback, start


def training_bars(db_path, request):
    """Completed regular-session bars strictly before the test start, last train_days sessions."""
    train_start, train_end = training_window(request)
    bars = load_bars(db_path, request.symbol.upper(), request.source, train_start, train_end,
                     bar_source=request.bar_source, interval=request.interval_minutes)
    days = sorted({bar["timestamp"][:10] for bar in bars})[-request.train_days:]
    keep = set(days)
    return [bar for bar in bars if bar["timestamp"][:10] in keep]


def features(bars):
    """Anonymized summary statistics and regime features."""
    if not bars:
        return {"bars": 0}
    closes = [bar["close"] for bar in bars]
    returns = [b / a - 1 for a, b in zip(closes, closes[1:]) if a > 0]
    mean = sum(returns) / len(returns) if returns else 0.0
    deviation = math.sqrt(sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)) if len(returns) > 1 else 0.0
    lag = (sum((a - mean) * (b - mean) for a, b in zip(returns, returns[1:])) / (deviation ** 2 * (len(returns) - 1))
           if len(returns) > 2 and deviation > 0 else 0.0)
    atrs = [value / bar["close"] * 100 for value, bar in zip(atr_series(bars, 14), bars) if value]
    regimes = regime_series(bars)
    known = [regime for regime in regimes if regime != "unknown"]
    sessions = {}
    for bar in bars:
        sessions.setdefault(bar["timestamp"][:10], []).append(bar)
    session_returns = [round((items[-1]["close"] / items[0]["open"] - 1) * 100, 4) for items in sessions.values()]
    volumes = [bar["volume"] for bar in bars if bar.get("volume") is not None]
    return {
        "bars": len(bars), "sessions": len(sessions),
        "total_return_pct": round((closes[-1] / bars[0]["open"] - 1) * 100, 4),
        "session_returns_pct": session_returns,
        "bar_return_std_pct": round(deviation * 100, 5),
        "return_autocorrelation_lag1": round(lag, 4),
        "median_atr_pct": round(sorted(atrs)[len(atrs) // 2], 5) if atrs else None,
        "mean_bar_range_pct": round(sum((b["high"] - b["low"]) / b["close"] for b in bars) / len(bars) * 100, 5),
        "trend_regime_share": round(sum(r == "trend" for r in known) / len(known), 4) if known else None,
        "last_regime": regimes[-1],
        "volume_coverage": round(len(volumes) / len(bars), 4),
        "quote_coverage": round(sum(bar.get("bid") is not None for bar in bars) / len(bars), 4),
    }


def _score(metrics):
    if metrics["trades"] < 3:
        return -1e9 + metrics["trades"]
    return metrics["return_pct"] - 0.5 * metrics["max_drawdown_pct"]


def grid_scores(bars, request):
    """Run the deterministic grid on training bars with the request's cost model."""
    results = []
    base = request.model_copy(update={"strategy": "RSI+EMA+VWAP", "strategy_settings": None})
    for name, settings in GRID:
        plan = {"primary": name, "settings": {name: settings}}
        try:
            report = run_engine(bars, base, plan)
        except ValueError as error:
            log.info("Grid candidate %s skipped: %s", name, error)
            continue
        metrics = report["metrics"]
        results.append({
            "strategy": name, "settings": report["resolved"][name]["settings"], "score": round(_score(metrics), 6),
            "metrics": {key: metrics[key] for key in ("net_pnl", "return_pct", "max_drawdown_pct", "profit_factor",
                                                      "win_rate", "expectancy_r", "cost_drag_pct", "trades")},
        })
    results.sort(key=lambda item: (-item["score"], item["strategy"]))
    return results


def training_snapshot(db_path, request):
    bars = training_bars(db_path, request)
    train_start, train_end = training_window(request)
    snapshot = {"window": {"from": train_start.isoformat(), "before": train_end.isoformat(),
                           "first_bar": bars[0]["timestamp"] if bars else None,
                           "last_bar": bars[-1]["timestamp"] if bars else None},
                "features": features(bars), "grid": []}
    if len(bars) >= MIN_TRAINING_BARS:
        snapshot["grid"] = grid_scores(bars, request)
    return snapshot


# ---------------------------------------------------------------------------
# Validation and fallback. Raw model output is never trusted.

def _allowed():
    """Registry single signals plus registry combined strategies."""
    return [*list_signals(), *(item["name"] for item in list_strategies())]


def _clamp(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return min(max(float(value), low), high)


def _text(value):
    return str(value or "").strip()[:MAX_TEXT]


def validate_plan(raw, snapshot, request):
    """Return a safe plan or raise ValueError. Adjustments record every clamp and drop."""
    if isinstance(raw, str):
        raw = json.loads(raw)
    if not isinstance(raw, dict):
        raise ValueError("Model plan is not an object.")
    adjustments, candidates, seen = [], [], set()
    allowed = _allowed()
    for item in raw.get("candidates") or []:
        if not isinstance(item, dict):
            adjustments.append("Dropped a non-object candidate.")
            continue
        try:
            name, spec = resolve_strategy(str(item.get("strategy", "")))
        except ValueError:
            adjustments.append(f"Dropped unknown strategy {str(item.get('strategy'))[:40]!r}.")
            continue
        if name == "sma":
            name = "sma_cross"
        if name not in allowed:
            adjustments.append(f"Dropped strategy {name!r}, which is not in the allowed list.")
            continue
        if name in seen:
            adjustments.append(f"Dropped duplicate candidate {name}.")
            continue
        seen.add(name)
        supplied = {}
        for parameter in item.get("parameters") or []:
            if isinstance(parameter, dict):
                component = str(parameter.get("component", ""))
                supplied.setdefault(component, {})[str(parameter.get("name", ""))] = parameter.get("value")
        settings = clamp_settings(spec["components"], supplied, adjustments)
        candidates.append({"strategy": name, "settings": settings, "rationale": _text(item.get("rationale"))})
        if len(candidates) == MAX_CANDIDATES:
            break
    if not candidates:
        raise ValueError("Model plan has no valid registry strategy.")
    names = {candidate["strategy"] for candidate in candidates}
    schedule = {}
    raw_schedule = raw.get("regime_schedule") if isinstance(raw.get("regime_schedule"), dict) else {}
    for regime in REGIMES:
        value = raw_schedule.get(regime)
        if value is None:
            continue
        choice = "flat" if str(value).strip().lower() == "flat" else None
        if choice is None:
            try:
                choice, _ = resolve_strategy(str(value))
                choice = "sma_cross" if choice == "sma" else choice
            except ValueError:
                choice = None
        if choice != "flat" and choice not in names:
            adjustments.append(f"Schedule for {regime} ignored: {str(value)[:40]!r} is not a candidate.")
            continue
        schedule[regime] = choice
    if schedule and set(schedule.values()) == {candidates[0]["strategy"]}:
        schedule = {}
    risk, raw_risk = {}, raw.get("risk") if isinstance(raw.get("risk"), dict) else {}
    defaults = {"risk_pct": request.risk_pct, "stop_atr": request.stop_atr, "target_atr": request.target_atr}
    for key, (low, high) in RISK_BOUNDS.items():
        value = _clamp(raw_risk.get(key), low, high)
        fallback = _clamp(defaults[key], low, high)
        if value is None:
            adjustments.append(f"Risk {key} missing or invalid; used {fallback}.")
            value = fallback
        elif value != raw_risk.get(key):
            adjustments.append(f"Clamped risk {key} from {raw_risk.get(key)} to {value}.")
        risk[key] = value
    scores = {}
    for item in snapshot.get("grid", []):
        scores.setdefault(item["strategy"], item)
    for candidate in candidates:
        match = scores.get(candidate["strategy"])
        candidate["in_sample"] = match["metrics"] if match else None
    return {
        "primary": candidates[0]["strategy"],
        "settings": {candidate["strategy"]: candidate["settings"] for candidate in candidates},
        "candidates": candidates, "regime_schedule": schedule, "risk": risk,
        "rationale": _text(raw.get("rationale")), "adjustments": adjustments,
    }


def fallback_plan(snapshot, request, reason):
    grid = snapshot.get("grid") or []
    best = grid[0] if grid else None
    risk = {key: _clamp(getattr(request, key), *RISK_BOUNDS[key]) for key in RISK_BOUNDS}
    if best:
        name, settings = best["strategy"], best["settings"]
        rationale = (f"Deterministic fallback: {name} had the best in-sample score "
                     f"({best['score']:.3f} = return% - 0.5 x drawdown%, min 3 trades) on pre-start data.")
    else:
        name = "RSI+EMA+VWAP"
        settings = clamp_settings(resolve_strategy(name)[1]["components"], {})
        rationale = ("Deterministic fallback: not enough pre-start bars to score the grid, "
                     f"so the default registry strategy {name} is used.")
    return {
        "primary": name, "settings": {name: settings},
        "candidates": [{"strategy": name, "settings": settings,
                        "rationale": "Best pre-start grid score." if best else "Registry default.",
                        "in_sample": best["metrics"] if best else None}],
        "regime_schedule": {}, "risk": risk, "rationale": rationale, "adjustments": [],
        "source": "fallback", "fallback_reason": reason,
    }


# ---------------------------------------------------------------------------
# Model access (async, out of band, never inside the bar loop).

def _api_key():
    return setting("OPENAI_API_KEY", "OPEN_API_KEY")


def configured_model():
    from .decisions import MODEL
    return setting(MODEL_SETTING) or MODEL


def _version(model_id):
    match = re.match(r"^gpt-(\d+(?:\.\d+)?)", model_id)
    return float(match.group(1)) if match else None


EXCLUDED = ("mini", "nano", "audio", "realtime", "tts", "transcribe", "image", "embedding", "search",
            "moderation", "instruct", "live", "pro", "codex", "chat")


def rank_models(ids, default):
    """Pick the highest gpt-N general model, preferring the configured default on ties."""
    usable = [model for model in ids if _version(model) is not None and not any(word in model for word in EXCLUDED)]
    if not usable:
        return default
    best = max(_version(model) for model in usable)
    if default in usable and _version(default) == best:
        return default
    return sorted(model for model in usable if _version(model) == best)[0]


async def resolve_model(client=None):
    """Explicit setting wins; otherwise list models once (cached) and degrade to the default."""
    explicit = setting(MODEL_SETTING)
    default = configured_model()
    if explicit or client is None:
        return explicit or default
    if _model_cache["id"] and time.monotonic() - _model_cache["at"] < MODEL_CACHE_SECONDS:
        return _model_cache["id"]
    try:
        page = await asyncio.wait_for(client.models.list(), timeout=10)
        ids = [model.id for model in getattr(page, "data", page)]
        chosen = rank_models(ids, default)
    except Exception as error:  # noqa: BLE001 - any discovery failure degrades to the default
        log.info("Model discovery unavailable (%s); using %s.", type(error).__name__, default)
        chosen = default
    _model_cache.update(id=chosen, at=time.monotonic())
    return chosen


async def _ask_openai(payload):
    from openai import AsyncOpenAI, BadRequestError
    key = _api_key()
    if not key:
        raise LookupError("no API key")
    async with AsyncOpenAI(api_key=key, timeout=MODEL_TIMEOUT_SECONDS, max_retries=0) as client:
        model = await resolve_model(client)
        arguments = {
            "model": model, "instructions": INSTRUCTIONS, "input": json.dumps(payload), "store": False,
            "max_output_tokens": 6000,
            "text": {"format": {"type": "json_schema", "name": "strategy_plan", "schema": PLAN_SCHEMA,
                                "strict": True}},
        }
        try:
            response = await client.responses.create(**arguments, reasoning={"effort": "high"})
        except BadRequestError:
            response = await client.responses.create(**arguments)
        return model, response.output_text


def model_payload(snapshot, request):
    """Everything the model may see: pre-start, anonymized, plus the allowed choices and bounds."""
    return {
        "instrument": "anonymized US equity, regular session",
        "bar_minutes": request.interval_minutes,
        "training_features": snapshot["features"],
        "in_sample_grid": [{key: item[key] for key in ("strategy", "settings", "score", "metrics")}
                           for item in snapshot["grid"][:12]],
        "allowed_strategies": _allowed(),
        "parameter_bounds": {component: {key: {"type": kind, "min": low, "max": high, "default": default}
                                         for key, (kind, low, high, default) in params.items()}
                             for component, params in PARAM_BOUNDS.items()},
        "risk_bounds": {key: {"min": low, "max": high} for key, (low, high) in RISK_BOUNDS.items()},
        "cost_model": {"half_spread_bps": request.half_spread_bps, "slippage_bps": request.slippage_bps,
                       "commission_per_share": request.commission_per_share},
        "regimes": list(REGIMES),
    }


async def choose_plan(snapshot, request, *, ask=None):
    """Ask the model for a plan; validate it; fall back deterministically on any problem."""
    if ask is None:
        if not _api_key():
            return fallback_plan(snapshot, request, "No OpenAI key is configured.")
        ask = _ask_openai
    if not snapshot.get("grid"):
        return fallback_plan(snapshot, request, "Not enough pre-start bars for a walk-forward plan.")
    try:
        model, raw = await asyncio.wait_for(ask(model_payload(snapshot, request)),
                                            timeout=MODEL_TIMEOUT_SECONDS + 15)
        plan = validate_plan(raw, snapshot, request)
    except Exception as error:  # noqa: BLE001 - never let the model path break a backtest
        # Class name only: provider messages can echo key fragments.
        log.info("Strategy picker fell back: %s", type(error).__name__)
        return fallback_plan(snapshot, request, f"Model plan unavailable ({type(error).__name__}).")
    plan.update(source="model", model=model, fallback_reason=None)
    return plan


async def plan_for(db_path, request, *, ask=None):
    snapshot = await asyncio.to_thread(training_snapshot, db_path, request)
    plan = await choose_plan(snapshot, request, ask=ask)
    plan["training"] = {"window": snapshot["window"], "features": snapshot["features"],
                        "grid": snapshot["grid"][:8]}
    plan.setdefault("model", None)
    return plan
