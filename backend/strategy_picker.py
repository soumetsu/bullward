"""Tier 2 strategy picker for backtests: a reasoning model plans, the engine executes.

The model sees only data from before the backtest start (walk-forward): anonymized summary
statistics, regime and volatility features, and in-sample scores from a deterministic grid
of registry strategies. It returns a structured plan (ranked candidates, parameters, a
regime-to-strategy schedule, risk and stop/target multiples, rationale). The plan is
validated and clamped against the registry and bounds; on any failure or a missing key the
best deterministic in-sample candidate is used instead. The bar loop in backtest.py then
runs the plan with zero model calls.

Scorecard grounding (Wave 7, optional): callers may pass the walk-forward scorecards from
backend/sweep.py. The model then sees which (strategy, horizon) rows passed the out-of-sample
pass bar, but it only suggests which candidates to try: ``apply_gate`` annotates every candidate
with its scorecard verdict, moves a passing candidate to the front when one exists, and never marks
a failing result as passing. Without scorecards the flow is unchanged.
"""

import asyncio
from datetime import UTC, datetime, timedelta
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
MAX_FOLDS = 4
MIN_FOLD_BARS = 20
MIN_OOS_TRADES = 3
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
inside `parameter_bounds` (component -> parameter -> min/max). Prioritize `walk_forward_ranking`
(out-of-sample cost-aware metrics rolled across prior train/test folds) over raw `in_sample_grid`
scores; penalize few trades, high cost drag, fold-to-fold instability and deep drawdowns, and use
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


def _wf_score(metrics, fold_returns):
    """Out-of-sample cost-aware walk-forward score: net return minus drawdown, instability and cost drag."""
    if metrics["trades"] < MIN_OOS_TRADES:
        return -1e9 + metrics["trades"]
    if len(fold_returns) > 1:
        mean = sum(fold_returns) / len(fold_returns)
        fold_std = math.sqrt(sum((r - mean) ** 2 for r in fold_returns) / (len(fold_returns) - 1))
    else:
        fold_std = 0.0
    drag = metrics.get("cost_drag_pct")
    drag_penalty = 0.01 * min(drag, 200.0) if drag is not None and drag > 0 else 0.0
    return metrics["return_pct"] - 0.5 * metrics["max_drawdown_pct"] - 0.25 * fold_std - drag_penalty


def walk_forward_folds(bars, *, max_folds=MAX_FOLDS, min_fold_bars=MIN_FOLD_BARS):
    """Roll expanding chronological (train, test) folds strictly inside pre-start ``bars``.

    Guarantees train[-1]['timestamp'] < test[0]['timestamp'] for every fold and strictly disjoint,
    increasing out-of-sample test windows. Uses session boundaries when >= 4 complete sessions exist,
    otherwise contiguous chronological bar blocks.
    """
    if len(bars) < MIN_TRAINING_BARS or max_folds < 1:
        return []
    ordered = sorted(bars, key=lambda bar: bar["timestamp"])
    sessions = []
    current_day = None
    for bar in ordered:
        day = bar["timestamp"][:10]
        if day != current_day:
            sessions.append([])
            current_day = day
        sessions[-1].append(bar)

    pairs = []
    if len(sessions) >= 4 and all(len(s) >= min_fold_bars for s in sessions):
        count = min(max_folds, len(sessions) - 1)
        start_idx = len(sessions) - count
        for idx in range(start_idx, len(sessions)):
            train = [bar for session in sessions[:idx] for bar in session]
            test = list(sessions[idx])
            if train and test and train[-1]["timestamp"] < test[0]["timestamp"]:
                pairs.append((train, test))
    else:
        target = min(max_folds, max(2, len(ordered) // max(min_fold_bars, 30) - 1))
        max_possible = len(ordered) // min_fold_bars - 1
        count = min(target, max_possible)
        if count < 1:
            return []
        boundaries = [round(i * len(ordered) / (count + 1)) for i in range(count + 2)]
        for idx in range(1, count + 1):
            train = ordered[:boundaries[idx]]
            test = ordered[boundaries[idx]:boundaries[idx + 1]]
            if len(train) >= min_fold_bars and len(test) >= min_fold_bars and train[-1]["timestamp"] < test[0]["timestamp"]:
                pairs.append((train, test))

    return [
        {
            "fold": index + 1,
            "train": train,
            "test": test,
            "train_bars": len(train),
            "test_bars": len(test),
            "train_start": train[0]["timestamp"],
            "train_end": train[-1]["timestamp"],
            "test_start": test[0]["timestamp"],
            "test_end": test[-1]["timestamp"],
        }
        for index, (train, test) in enumerate(pairs)
    ]


def _grouped_grid():
    grouped = {}
    for name, settings in GRID:
        grouped.setdefault(name, []).append(settings)
    return list(grouped.items())


def _pick_train_variant(name, variants, train_bars, base):
    """Select the best parameter variant for ``name`` using ONLY ``train_bars`` (never test data)."""
    if len(variants) == 1:
        return variants[0]
    best_variant, best_score = variants[0], None
    for settings in variants:
        try:
            report = run_engine(train_bars, base, {"primary": name, "settings": {name: settings}})
        except ValueError:
            continue
        score = _score(report["metrics"])
        if best_score is None or score > best_score:
            best_score, best_variant = score, settings
    return best_variant


def walk_forward_ranking(bars, request, *, max_folds=MAX_FOLDS, scorecards=None):
    """Rank registry strategies by out-of-sample cost-aware metrics across rolling pre-start folds.

    With ``scorecards`` each ranking entry also carries ``gate`` (the matching scorecard verdict or
    None when no scorecard covers it); the ranking order itself is unchanged."""
    folds = walk_forward_folds(bars, max_folds=max_folds)
    if not folds:
        return {"folds": [], "ranking": []}
    verdicts = scorecard_index(scorecards, request) if scorecards is not None else None
    base = request.model_copy(update={"strategy": "RSI+EMA+VWAP", "strategy_settings": None})
    ranking = []
    for name, variants in _grouped_grid():
        fold_metrics = []
        fold_returns = []
        all_trades = []
        oos_net = 0.0
        oos_gross = 0.0
        oos_costs = 0.0
        compounded = 1.0
        worst_dd = 0.0
        positive_folds = 0
        resolved_settings = None
        for fold in folds:
            chosen = _pick_train_variant(name, variants, fold["train"], base)
            try:
                report = run_engine(fold["test"], base, {"primary": name, "settings": {name: chosen}})
            except ValueError as error:
                log.info("Walk-forward fold %s skipped for %s: %s", fold["fold"], name, error)
                continue
            metrics = report["metrics"]
            resolved_settings = report["resolved"][name]["settings"]
            all_trades.extend(report["trades"])
            oos_net += metrics["net_pnl"]
            oos_gross += metrics["gross_pnl"]
            oos_costs += metrics["total_costs"]
            compounded *= 1.0 + metrics["return_pct"] / 100.0
            worst_dd = max(worst_dd, metrics["max_drawdown_pct"])
            fold_returns.append(metrics["return_pct"])
            if metrics["net_pnl"] > 0:
                positive_folds += 1
            fold_metrics.append({
                "fold": fold["fold"],
                "net_pnl": round(metrics["net_pnl"], 6),
                "return_pct": round(metrics["return_pct"], 6),
                "max_drawdown_pct": round(metrics["max_drawdown_pct"], 6),
                "cost_drag_pct": metrics["cost_drag_pct"],
                "trades": metrics["trades"],
            })
        if not fold_metrics:
            continue
        trades = len(all_trades)
        wins = [trade["net_pnl"] for trade in all_trades if trade["net_pnl"] > 0]
        losses = [trade["net_pnl"] for trade in all_trades if trade["net_pnl"] < 0]
        r_values = [trade["r_multiple"] for trade in all_trades if trade.get("r_multiple") is not None]
        oos_return_pct = (compounded - 1.0) * 100.0
        oos_cost_drag = (oos_costs / abs(oos_gross) * 100.0) if oos_gross else None
        oos_pf = (sum(wins) / -sum(losses)) if losses else None
        oos_win_rate = (len(wins) / trades * 100.0) if trades else None
        oos_expectancy_r = (sum(r_values) / len(r_values)) if r_values else None
        agg = {
            "net_pnl": round(oos_net, 6),
            "gross_pnl": round(oos_gross, 6),
            "total_costs": round(oos_costs, 6),
            "return_pct": round(oos_return_pct, 6),
            "max_drawdown_pct": round(worst_dd, 6),
            "profit_factor": None if oos_pf is None else round(oos_pf, 6),
            "win_rate": None if oos_win_rate is None else round(oos_win_rate, 6),
            "expectancy_r": None if oos_expectancy_r is None else round(oos_expectancy_r, 6),
            "cost_drag_pct": None if oos_cost_drag is None else round(oos_cost_drag, 6),
            "trades": trades,
        }
        # Final settings for test-window execution are chosen strictly from pre-start bars.
        final_variant = _pick_train_variant(name, variants, bars, base) if len(variants) > 1 else variants[0]
        final_settings = clamp_settings(resolve_strategy(name)[1]["components"], final_variant) if final_variant else (
            resolved_settings or clamp_settings(resolve_strategy(name)[1]["components"], {})
        )
        oos_score = round(_wf_score(agg, fold_returns), 6)
        ranking.append({
            "strategy": name,
            "settings": final_settings,
            "score": oos_score,
            "oos_score": oos_score,
            "folds_evaluated": len(fold_metrics),
            "positive_folds": positive_folds,
            "metrics": agg,
            "fold_metrics": fold_metrics,
        })
    ranking.sort(key=lambda item: (-item["oos_score"], item["strategy"]))
    if verdicts is not None:
        for item in ranking:
            item["gate"] = verdicts.get(_family(item["strategy"]))
    fold_summary = [
        {key: fold[key] for key in ("fold", "train_bars", "test_bars", "train_start", "train_end", "test_start", "test_end")}
        for fold in folds
    ]
    return {"folds": fold_summary, "ranking": ranking}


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
                "features": features(bars), "grid": [], "walk_forward": {"folds": [], "ranking": []}}
    if len(bars) >= MIN_TRAINING_BARS:
        snapshot["walk_forward"] = walk_forward_ranking(bars, request)
        snapshot["grid"] = grid_scores(bars, request)
    return snapshot


# ---------------------------------------------------------------------------
# Scorecard grounding (Tier 2 suggestions only; the pass bar is never overridden).

SCORECARD_NOTE = ("`scorecards` are honest walk-forward results (out-of-sample, after costs and tax) for this "
                  "symbol. Prefer strategies whose scorecard passed; a failed scorecard cannot be made to pass by "
                  "your choice. If none passed, say so in the rationale.")
MAX_GROUNDING_ROWS = 12


def _family(name):
    try:
        canonical, _ = resolve_strategy(str(name))
    except ValueError:
        return str(name)
    return "sma_cross" if canonical == "sma" else canonical


def _matches(card, request):
    if str(card.get("symbol", "")).upper() != request.symbol.upper():
        return False
    horizon = getattr(request, "horizon", None)
    if horizon is not None and card.get("horizon") != horizon:
        return False
    interval = {1: "1m", 5: "5m", 15: "15m", 30: "30m", 60: "1h", 390: "1d"}.get(
        getattr(request, "interval_minutes", None)
    )
    if interval is None or card.get("interval") != interval:
        return False
    end = (card.get("period") or {}).get("end")
    if end is not None:
        try:
            end_at = datetime.fromisoformat(str(end).replace("Z", "+00:00"))
            start_at = request.start
            if end_at.tzinfo is None or start_at.tzinfo is None or end_at > start_at:
                return False
        except (TypeError, ValueError):
            return False
    return True


def _verdict_key(verdict):
    value = verdict["net_pnl_after_tax"]
    return verdict["passed"], value if value is not None else float("-inf")


def scorecard_index(scorecards, request):
    """{strategy family: verdict} for the request's symbol (and horizon when set). A family counts as
    passing when any of its matching scorecards passed; the best such scorecard is kept."""
    verdicts = {}
    for card in scorecards or []:
        if not isinstance(card, dict) or not _matches(card, request):
            continue
        family = _family(card.get("strategy"))
        metrics = card.get("metrics") or {}
        verdict = {"passed": card.get("passed") is True, "horizon": card.get("horizon"),
                   "interval": card.get("interval"), "net_pnl_after_tax": metrics.get("net_pnl_after_tax"),
                   "trades": metrics.get("trades"),
                   "failed_checks": [c.get("name") for c in card.get("checks") or [] if not c.get("ok")]}
        current = verdicts.get(family)
        if current is None or _verdict_key(verdict) > _verdict_key(current):
            verdicts[family] = verdict
    return verdicts


def scorecard_grounding(scorecards, request, *, limit=MAX_GROUNDING_ROWS):
    """Compact, anonymized scorecard rows for the model payload (no symbol names or dates)."""
    rows = []
    for card in scorecards or []:
        if not isinstance(card, dict) or not _matches(card, request):
            continue
        metrics = card.get("metrics") or {}
        rows.append({"strategy": _family(card.get("strategy")), "horizon": card.get("horizon"),
                     "interval": card.get("interval"), "passed": card.get("passed") is True,
                     "failed_checks": [c.get("name") for c in card.get("checks") or [] if not c.get("ok")],
                     "metrics": {key: metrics.get(key) for key in (
                         "net_pnl_after_tax", "profit_factor", "max_drawdown_pct", "trades", "win_rate",
                         "expectancy_r", "folds_total", "folds_positive", "trials")}})
    rows.sort(key=lambda row: (not row["passed"], -(row["metrics"]["net_pnl_after_tax"] or 0.0), row["strategy"]))
    return {"none_pass": not any(row["passed"] for row in rows), "rows": rows[:limit], "note": SCORECARD_NOTE}


def apply_gate(plan, scorecards, request):
    """Annotate plan candidates with their scorecard verdicts. A passing candidate (if any) becomes the
    primary; nothing is ever marked as passing unless its scorecard passed."""
    verdicts = scorecard_index(scorecards, request)
    candidates = plan.get("candidates") or []
    for candidate in candidates:
        verdict = verdicts.get(_family(candidate["strategy"]))
        candidate["scorecard_passed"] = verdict["passed"] if verdict else None
        candidate["scorecard"] = verdict
    passing = [c for c in candidates if c.get("scorecard_passed")]
    adjustments = plan.setdefault("adjustments", [])
    if passing and candidates[0] is not passing[0]:
        candidates.remove(passing[0])
        candidates.insert(0, passing[0])
        adjustments.append(f"Moved {passing[0]['strategy']} first because its walk-forward scorecard passed.")
        plan["primary"] = passing[0]["strategy"]
        plan.setdefault("settings", {})[passing[0]["strategy"]] = passing[0]["settings"]
    any_pass = any(v["passed"] for v in verdicts.values())
    if not any_pass:
        note = "No strategy passed the walk-forward pass bar for this symbol; this plan is unvalidated."
    elif passing:
        note = "The primary strategy passed the walk-forward pass bar."
    else:
        note = "Some strategies passed the bar, but none of this plan's candidates did."
    plan["gate"] = {"none_pass": not any_pass,
                    "primary_passed": bool(candidates and candidates[0].get("scorecard_passed")),
                    "passing_strategies": sorted(f for f, v in verdicts.items() if v["passed"]), "note": note}
    return plan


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
    oos_scores = {}
    for item in (snapshot.get("walk_forward") or {}).get("ranking") or []:
        oos_scores.setdefault(item["strategy"], item)
    for candidate in candidates:
        match = scores.get(candidate["strategy"])
        candidate["in_sample"] = match["metrics"] if match else None
        oos = oos_scores.get(candidate["strategy"])
        candidate["out_of_sample"] = oos["metrics"] if oos else None
    return {
        "primary": candidates[0]["strategy"],
        "settings": {candidate["strategy"]: candidate["settings"] for candidate in candidates},
        "candidates": candidates, "regime_schedule": schedule, "risk": risk,
        "rationale": _text(raw.get("rationale")), "adjustments": adjustments,
    }


def fallback_plan(snapshot, request, reason):
    wf = snapshot.get("walk_forward") or {}
    wf_ranking = wf.get("ranking") or []
    grid = snapshot.get("grid") or []
    risk = {key: _clamp(getattr(request, key), *RISK_BOUNDS[key]) for key in RISK_BOUNDS}
    if wf_ranking:
        best = wf_ranking[0]
        name, settings = best["strategy"], best["settings"]
        in_sample = next((item["metrics"] for item in grid if item["strategy"] == name), None)
        folds = best.get("folds_evaluated") or len(wf.get("folds") or [])
        rationale = (f"Deterministic walk-forward fallback: {name} ranked first out-of-sample "
                     f"(score {best['oos_score']:.3f} across {folds} pre-start folds, cost-aware).")
        candidate = {
            "strategy": name, "settings": settings,
            "rationale": f"Top out-of-sample walk-forward rank across {folds} pre-start folds.",
            "out_of_sample": best["metrics"], "in_sample": in_sample,
        }
    elif grid:
        best = grid[0]
        name, settings = best["strategy"], best["settings"]
        rationale = (f"Deterministic fallback: {name} had the best in-sample score "
                     f"({best['score']:.3f} = return% - 0.5 x drawdown%, min 3 trades) on pre-start data.")
        candidate = {
            "strategy": name, "settings": settings,
            "rationale": "Best pre-start grid score.",
            "in_sample": best["metrics"], "out_of_sample": None,
        }
    else:
        name = "RSI+EMA+VWAP"
        settings = clamp_settings(resolve_strategy(name)[1]["components"], {})
        rationale = ("Deterministic fallback: not enough pre-start bars to score the grid, "
                     f"so the default registry strategy {name} is used.")
        candidate = {
            "strategy": name, "settings": settings,
            "rationale": "Registry default.",
            "in_sample": None, "out_of_sample": None,
        }
    return {
        "primary": name, "settings": {name: settings},
        "candidates": [candidate],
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


def current_model() -> str:
    """The model a call would use right now without discovery: the explicit setting, else a fresh discovered model,
    else the default (Prompt 87, AC-5: metered and sent model must match)."""
    explicit = setting(MODEL_SETTING)
    if explicit:
        return explicit
    if _model_cache["id"] and time.monotonic() - _model_cache["at"] < MODEL_CACHE_SECONDS:
        return _model_cache["id"]
    return configured_model()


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


def model_payload(snapshot, request, scorecards=None):
    """Everything the model may see: pre-start, anonymized, plus the allowed choices and bounds.
    ``scorecards`` (optional) adds compact walk-forward scorecard rows as grounding."""
    wf = snapshot.get("walk_forward") or {}
    payload = {
        "instrument": "anonymized US equity, regular session",
        "bar_minutes": request.interval_minutes,
        "training_features": snapshot["features"],
        "walk_forward_folds": [
            {"fold": item["fold"], "train_bars": item["train_bars"], "test_bars": item["test_bars"]}
            for item in wf.get("folds") or []
        ],
        "walk_forward_ranking": [
            {key: item[key] for key in ("strategy", "settings", "oos_score", "folds_evaluated", "positive_folds", "metrics")}
            for item in (wf.get("ranking") or [])[:12]
        ],
        "in_sample_grid": [{key: item[key] for key in ("strategy", "settings", "score", "metrics")}
                           for item in (snapshot.get("grid") or [])[:12]],
        "allowed_strategies": _allowed(),
        "parameter_bounds": {component: {key: {"type": kind, "min": low, "max": high, "default": default}
                                         for key, (kind, low, high, default) in params.items()}
                             for component, params in PARAM_BOUNDS.items()},
        "risk_bounds": {key: {"min": low, "max": high} for key, (low, high) in RISK_BOUNDS.items()},
        "cost_model": {"half_spread_bps": request.half_spread_bps, "slippage_bps": request.slippage_bps,
                       "commission_per_share": request.commission_per_share},
        "regimes": list(REGIMES),
    }
    if scorecards is not None:
        payload["scorecards"] = scorecard_grounding(scorecards, request)
    return payload


async def choose_plan(snapshot, request, *, ask=None, scorecards=None):
    """Ask the model for a plan; validate it; fall back deterministically on any problem.
    With ``scorecards`` the plan is annotated by ``apply_gate`` (the model never overrides the gate)."""
    plan = await _choose_plan(snapshot, request, ask=ask, scorecards=scorecards)
    return apply_gate(plan, scorecards, request) if scorecards is not None else plan


async def _choose_plan(snapshot, request, *, ask=None, scorecards=None):
    if ask is None:
        if not _api_key():
            return fallback_plan(snapshot, request, "No OpenAI key is configured.")
        ask = _ask_openai
    has_ranking = bool((snapshot.get("walk_forward") or {}).get("ranking") or snapshot.get("grid"))
    if not has_ranking:
        return fallback_plan(snapshot, request, "Not enough pre-start bars for a walk-forward plan.")
    try:
        payload = model_payload(snapshot, request) if scorecards is None else \
            model_payload(snapshot, request, scorecards)
        model, raw = await asyncio.wait_for(ask(payload), timeout=MODEL_TIMEOUT_SECONDS + 15)
        plan = validate_plan(raw, snapshot, request)
    except Exception as error:  # noqa: BLE001 - never let the model path break a backtest
        # Class name only: provider messages can echo key fragments.
        log.info("Strategy picker fell back: %s", type(error).__name__)
        return fallback_plan(snapshot, request, f"Model plan unavailable ({type(error).__name__}).")
    plan.update(source="model", model=model, fallback_reason=None)
    return plan


async def plan_for(db_path, request, *, ask=None, scorecards=None):
    snapshot = await asyncio.to_thread(training_snapshot, db_path, request)
    plan = await choose_plan(snapshot, request, ask=ask, scorecards=scorecards)
    wf = snapshot.get("walk_forward") or {}
    plan["training"] = {
        "window": snapshot["window"],
        "features": snapshot["features"],
        "grid": snapshot["grid"][:8],
        "walk_forward": {"folds": wf.get("folds") or [], "ranking": (wf.get("ranking") or [])[:8]},
    }
    plan.setdefault("model", None)
    return plan
