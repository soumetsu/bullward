"""Walk-forward strategy sweep: an honest results table by symbol x horizon x interval x strategy.

Procedure for every (symbol, horizon, interval) series of completed regular-session bars:

1. Rolling session folds from backend/horizons.py: train on ``train_sessions`` sessions, test on
   the next ``test_sessions`` sessions, step by ``test_sessions`` (test windows never overlap and every
   train bar precedes every test bar). Folds are anchored to the newest session. Only the most recent
   ``Horizon.fold_limit(interval)`` folds are used (12 by default; 20 for scalp 5m bars so all of
   Schwab's ~260-day depth is tested; 40 for daily swing bars so about 10 years is tested out of sample).
2. For each strategy FAMILY (e.g. ema_cross) the candidate set is its parameter variants x the exit
   profiles from exits.profile_grid(horizon) (evenly sampled, bounded). In each fold the best candidate
   is chosen on the TRAIN segment only (score: after-tax return % minus half the max drawdown %, at
   least MIN_TRAIN_TRADES trades; ties keep the earlier candidate), then run once on the TEST segment.
   The test run starts with the equity the previous test fold ended with, so the out-of-sample (OOS)
   equity curve is continuous. Indicators are computed once over the whole series; every value uses
   only bars up to and including its own bar, so warmup from earlier bars is real history, not
   look-ahead. Signals decided on a bar's close fill at the next bar's open plus spread, slippage,
   fees and the horizon's execution delay.
3. The OOS trades of all folds feed backend/scorecard.py (gate checks, 35% flat tax).
4. Each scorecard also gets a ``benchmark`` block (information only, never part of ``passed``, the ranking
   or the haircut): buy-and-hold of the symbol over exactly the same OOS bars and starting equity, the rule's
   time in market and return per unit of exposure. Swing scorecards note survivorship bias.

Costs: each symbol's half-spread and slippage come from backend/costs.py (``cost_mode``: default table,
flat 1.0 + 1.0 bp, or measured p75 spreads), resolved once per sweep BEFORE any result is computed. Every
scorecard records the ``cost_profile`` it used, and the config hash includes the cost mode and the
resolved values, so flat and calibrated runs never share a checkpoint.

Data depth: every scorecard carries ``data_depth`` (bars, sessions, OOS sessions, folds, provider depth).
When the trade count misses the bar and the series already spans most of what Schwab keeps for that
interval, the notes say plainly that history depth, not strategy quality, limited the result.

Multiple-testing control (documented rule):
* ``trials`` in every scorecard counts ALL distinct candidate configurations evaluated for that
  (symbol, horizon) across intervals and families, so the selection burden is visible.
* The gate already requires strictly more than half of the OOS folds to be profitable.
* Each result also gets a haircut: the per-trade OOS t-statistic minus the expected maximum of
  ``trials`` independent standard normals (Bailey and Lopez de Prado's approximation); results whose
  deflated t is <= 0 are reported as "not significant after N trials". A Bonferroni-adjusted p-value is
  reported too. The haircut is reported and used for ranking; it does not change ``passed`` (the
  pass bar is the user's), but the summary counts how many passing rows survive it.

Ranking of passing rows: after-tax OOS expectancy per trade, then the positive-fold fraction, then the
deflated t. If nothing passes, ``summary["none_pass"]`` is True and the message says so plainly.

Compute is bounded (candidates per family, bars per series, folds) and deterministic. ``run_sweep``
is synchronous and CPU-bound: from async code use ``run_sweep_async``, which loads bars through
backend/horizons.py and runs the sweep in a worker thread. Never call it inside a request handler.
Results can be checkpointed per (symbol, horizon) and resumed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from statistics import NormalDist

from . import horizons as horizon_mod
from .backtest import atr_series, regime_series, signal_series, simulate_bars
from .horizons import MAX_BARS, FoldSpec, get_horizon, horizon_request, walk_forward_folds
from . import costs as cost_mod
from .scorecard import DEFAULT_GATE, GateConfig, build_scorecard, buy_hold_benchmark, merge_gate
from .tax import DEFAULT_TAX_RATE, validate_rate

MIN_TRAIN_TRADES = 5
MAX_EXIT_PROFILES = 8
MAX_CANDIDATES_PER_FAMILY = 24
EULER_GAMMA = 0.5772156649015329

# Strategy families and their bounded parameter variants (settings dicts for backtest.signal_series).
FAMILIES = {
    "ema_cross": ({"ema_cross": {"short": 9, "long": 21}}, {"ema_cross": {"short": 20, "long": 50}}),
    "sma_cross": ({"sma_cross": {"short": 10, "long": 30}}, {"sma_cross": {"short": 20, "long": 50}}),
    "macd": ({}, {"macd": {"fast": 8, "slow": 21, "signal": 5}}),
    "rsi": ({}, {"rsi": {"period": 7, "bullish": 60, "bearish": 40}}),
    "adx": ({}, {"adx": {"threshold": 28}}),
    "vwap": ({"vwap": {"deadband": 0.001}},),
    "orb": ({}, {"orb": {"opening_bars": 30}}),
    "RSI+EMA+VWAP": ({},),
    # Short-RSI mean reversion for daily swing bars (indicators.rsi_reversion_signal). Added because every
    # existing swing family is trend/momentum-following and the swing near-misses failed on trade count:
    # a pullback-buying family trades more often on daily bars and in a different regime. Classic
    # Connors RSI(2) 10/90 with a 200-day trend filter, and a looser RSI(3) 15/85 with a 100-day filter.
    "rsi_reversion": ({"rsi_reversion": {"period": 2, "oversold": 10, "overbought": 90, "trend_sma": 200}},
                      {"rsi_reversion": {"period": 3, "oversold": 15, "overbought": 85, "trend_sma": 100}}),
}
# Interval-specific opening range bar counts for ORB so 15m/1h sessions evaluate 30-120m opening ranges
# instead of impossible multi-day counts (15 bars exceeds the 7-bar regular session on 1h).
_ORB_VARIANTS_BY_INTERVAL = {
    "1m": ({}, {"orb": {"opening_bars": 30}}),
    "5m": ({"orb": {"opening_bars": 3}}, {"orb": {"opening_bars": 6}}),
    "15m": ({"orb": {"opening_bars": 2}}, {"orb": {"opening_bars": 4}}),
    "1h": ({"orb": {"opening_bars": 1}}, {"orb": {"opening_bars": 2}}),
}
SURVIVORSHIP_NOTE = ("Survivorship: the universe is today's large, liquid names, so long-only results over past "
                     "years are flattered by survivorship (names that faded are not in the list).")
# Session-anchored signals (VWAP, opening range) are meaningless on daily bars.
HORIZON_FAMILIES = {
    "scalp": ("ema_cross", "sma_cross", "macd", "rsi", "adx", "vwap", "orb", "RSI+EMA+VWAP"),
    "intraday": ("ema_cross", "sma_cross", "macd", "rsi", "adx", "vwap", "orb", "RSI+EMA+VWAP"),
    "swing": ("ema_cross", "sma_cross", "macd", "rsi", "adx", "rsi_reversion"),
}


# --------------------------------------------------------------------------- candidates

def _sample(items: list, limit: int) -> list:
    """Evenly spaced, deterministic subset that always keeps the first item (the default profile)."""
    if limit <= 0 or len(items) <= limit:
        return list(items)
    if limit == 1:
        return [items[0]]
    indices = sorted({round(i * (len(items) - 1) / (limit - 1)) for i in range(limit)})
    return [items[i] for i in indices]


def exit_profiles(horizon: str, limit: int = MAX_EXIT_PROFILES) -> list[dict | None]:
    """Exit-profile dicts from exits.profile_grid(horizon), evenly sampled to ``limit``."""
    try:
        from . import exits
    except ImportError:  # pragma: no cover - exits.py ships with Wave 7
        return [None]
    return [profile.to_dict() for profile in _sample(list(exits.profile_grid(horizon)), limit)]


def family_variants(family: str, interval: str | None = None) -> tuple:
    """Bounded parameter variants for ``family``, adapting ORB bar counts to the bar interval."""
    if family not in FAMILIES:
        raise ValueError(f"Unknown strategy family {family!r}.")
    if family == "orb" and interval in _ORB_VARIANTS_BY_INTERVAL:
        return _ORB_VARIANTS_BY_INTERVAL[interval]
    return FAMILIES[family]


def candidates_for(family: str, horizon: str, *, max_exit_profiles: int = MAX_EXIT_PROFILES,
                   max_candidates: int = MAX_CANDIDATES_PER_FAMILY, profiles=None,
                   interval: str | None = None) -> list[dict]:
    """Bounded candidate list for one family: parameter variants x exit profiles."""
    variants = family_variants(family, interval)
    profiles = exit_profiles(horizon, max_exit_profiles) if profiles is None else profiles
    out = [{"family": family, "params": params, "exit_profile": profile, "variant": v, "profile_index": p}
           for v, params in enumerate(variants) for p, profile in enumerate(profiles)]
    return out[:max_candidates]


# --------------------------------------------------------------------------- multiple testing

def expected_max_z(trials: int) -> float:
    """Expected maximum of ``trials`` independent standard normals (0 for one trial)."""
    if trials <= 1:
        return 0.0
    normal = NormalDist()
    return ((1 - EULER_GAMMA) * normal.inv_cdf(1 - 1 / trials)
            + EULER_GAMMA * normal.inv_cdf(1 - 1 / (trials * math.e)))


def multiple_testing(pnls: list[float], trials: int) -> dict:
    """Per-trade t-stat, haircut for ``trials`` and a Bonferroni-adjusted one-sided p-value."""
    n = len(pnls)
    if n < 2:
        return {"t_stat": None, "expected_max_t": round(expected_max_z(trials), 4), "deflated_t": None,
                "p_value": None, "p_bonferroni": None, "significant": False, "trials": trials}
    mean = sum(pnls) / n
    sd = math.sqrt(sum((x - mean) ** 2 for x in pnls) / (n - 1))
    t = mean / sd * math.sqrt(n) if sd > 0 else (math.inf if mean > 0 else (-math.inf if mean < 0 else 0.0))
    t = max(min(t, 1e6), -1e6)
    p = 1 - NormalDist().cdf(t)
    e_max = expected_max_z(trials)
    return {"t_stat": round(t, 4), "expected_max_t": round(e_max, 4), "deflated_t": round(t - e_max, 4),
            "p_value": p, "p_bonferroni": min(1.0, p * max(1, trials)), "significant": t - e_max > 0,
            "trials": trials}


# --------------------------------------------------------------------------- evaluation

def _score(trades, curve, starting_equity, tax_rate):
    if len(trades) < MIN_TRAIN_TRADES:
        return -1e9 + len(trades)
    net = curve[-1]["equity"] - starting_equity if curve else 0.0
    after = net * (1 - tax_rate) if net > 0 else net
    peak, worst = starting_equity, 0.0
    for point in curve:
        peak = max(peak, point["equity"])
        worst = max(worst, (peak - point["equity"]) / peak * 100 if peak > 0 else 0.0)
    return after / starting_equity * 100 - 0.5 * worst


def _plan(candidate, lo, hi, cache):
    name = candidate["family"]
    key = (name, candidate["variant"])
    plan = {"primary": name, "settings": {name: candidate["params"]}, "votes": {name: cache["votes"][key][lo:hi]},
            "atrs": cache["atrs"][lo:hi], "exit_profile": candidate["exit_profile"]}
    if cache.get("regimes") is not None:
        plan["regimes"] = cache["regimes"][lo:hi]
    return plan


def _series_cache(bars, families, request, interval: str | None = None):
    votes = {}
    for family in families:
        for variant, params in enumerate(family_variants(family, interval)):
            _, _, series = signal_series(family, bars, params, short=request.short, long=request.long)
            votes[(family, variant)] = series
    return {"votes": votes, "atrs": atr_series(bars, request.atr_period), "regimes": regime_series(bars)}


def _fingerprint(bars):
    if not bars:
        return "empty"
    text = f"{len(bars)}|{bars[0]['timestamp']}|{bars[-1]['timestamp']}|{sum(b['close'] for b in bars):.6f}"
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def data_depth(interval: str, bars: list[dict], folds: list[dict], fold_spec: FoldSpec,
               max_folds: int) -> dict:
    """How much history this series really had, and whether Schwab's depth (not the strategy) is the limit.

    ``provider_limited`` is True when the series already spans at least 80% of the calendar days Schwab keeps
    for this interval, so a longer window cannot be fetched."""
    sessions = horizon_mod.session_groups(bars)
    span_days = (_parse(bars[-1]["timestamp"]) - _parse(bars[0]["timestamp"])).days + 1 if bars else 0
    depth_days = horizon_mod.provider_depth_days(interval)
    oos_sessions = len(folds) * fold_spec.test_sessions
    oos_years = None
    if folds:
        oos_years = round(((_parse(bars[folds[-1]["test"][1] - 1]["timestamp"])
                            - _parse(bars[folds[0]["test"][0]]["timestamp"])).days + 1) / 365.25, 2)
    possible = max(0, (len(sessions) - fold_spec.train_sessions) // fold_spec.test_sessions) if sessions else 0
    return {"bars": len(bars), "sessions": len(sessions), "span_days": span_days, "folds": len(folds),
            "folds_possible": possible, "fold_limit": max_folds, "oos_sessions": oos_sessions,
            "oos_years": oos_years, "train_sessions": fold_spec.train_sessions,
            "test_sessions": fold_spec.test_sessions, "provider": "schwab", "provider_depth_days": depth_days,
            "provider_limited": bool(bars) and span_days >= 0.8 * depth_days}


def _depth_note(depth: dict, interval: str, trades: int, gate: GateConfig) -> str | None:
    if trades >= gate.min_trades:
        return None
    if depth["provider_limited"]:
        return (f"Data depth, not strategy quality, limits the trade count: Schwab keeps only about "
                f"{depth['provider_depth_days']} days of {interval} history, giving {depth['oos_sessions']} "
                f"out-of-sample sessions in {depth['folds']} folds. {trades} trades cannot reach "
                f"{gate.min_trades} on this depth; do not read the miss as evidence for or against the strategy.")
    if depth["folds"] and depth["folds"] < depth["folds_possible"]:
        return (f"Only {depth['folds']} of {depth['folds_possible']} possible folds were kept (fold limit "
                f"{depth['fold_limit']}); the trade count is limited by that setting, not by Schwab's history.")
    if depth["folds"]:
        return (f"{trades} trades over about {depth['oos_years']} years out of sample. Schwab keeps more "
                f"{interval} history (about {depth['provider_depth_days']} days) than this window used "
                f"({depth['span_days']} days), so the low count reflects the window and how rarely this strategy "
                "trades, not provider depth.")
    return None


def evaluate_series(symbol: str, horizon: str, interval: str, bars: list[dict], *, families=None,
                    gate: GateConfig = DEFAULT_GATE, tax_rate: float = DEFAULT_TAX_RATE,
                    starting_equity: float = 10_000.0, fold_spec: FoldSpec | None = None,
                    max_folds: int | None = None, max_exit_profiles: int = MAX_EXIT_PROFILES,
                    max_candidates: int = MAX_CANDIDATES_PER_FAMILY, allow_short: bool = False,
                    request_overrides: dict | None = None, trials: int | None = None,
                    cost_mode: str = "default", cost_profile: "cost_mod.CostProfile | None" = None) -> list[dict]:
    """Walk-forward results for one (symbol, horizon, interval) series: one entry per family,
    {"scorecard", "detail"}. ``trials`` overrides the trial count shown (the sweep passes the total
    for the symbol and horizon); by default it is this series' own candidate count. ``max_folds`` None
    uses the horizon's per-interval fold limit. Costs: ``cost_profile`` (resolved by the caller) or the
    symbol's profile for ``cost_mode``; explicit cost fields in ``request_overrides`` win and are recorded."""
    spec = get_horizon(horizon)
    families = tuple(families or HORIZON_FAMILIES[spec.name])
    bars = bars[-MAX_BARS:]
    fold_spec = fold_spec or spec.folds[interval]
    max_folds = spec.fold_limit(interval) if max_folds is None else max_folds
    profile = cost_profile if cost_profile is not None else cost_mod.profile_for(symbol, cost_mode)
    profile = cost_mod.apply_overrides(profile, request_overrides)
    overrides = {"allow_short": allow_short, "starting_equity": starting_equity,
                 **{k: v for k, v in (request_overrides or {}).items() if k not in cost_mod.COST_FIELDS}}
    base = horizon_request(symbol, spec.name, interval, cost_profile=profile, **overrides)
    folds = walk_forward_folds(bars, fold_spec, max_folds=max_folds)
    depth = data_depth(interval, bars, folds, fold_spec, max_folds)
    candidates = {family: candidates_for(family, spec.name, max_exit_profiles=max_exit_profiles,
                                         max_candidates=max_candidates, interval=interval) for family in families}
    series_trials = sum(len(items) for items in candidates.values())
    shown_trials = trials if trials is not None else series_trials
    cache = _series_cache(bars, families, base, interval=interval) if folds else None
    results = []
    for family in families:
        oos_trades, equities, fold_net, fold_pnls, total_costs, chosen = [], [starting_equity], [], [], 0.0, []
        equity = starting_equity
        notes = []
        for fold in folds:
            tr_lo, tr_hi = fold["train"]
            te_lo, te_hi = fold["test"]
            if equity <= 0:
                # Capital is ruined. Preserve the actual (non-positive) curve and count later
                # walk-forward folds as flat instead of silently restarting them with one dollar.
                previous = chosen[-1]
                equities.append(equity)
                fold_net.append(0.0)
                fold_pnls.append([])
                chosen.append({"fold": fold["fold"], "train_start": fold["train_start"],
                               "train_end": fold["train_end"], "test_start": fold["test_start"],
                               "test_end": fold["test_end"], "variant": previous["variant"],
                               "profile_index": previous["profile_index"], "params": previous["params"],
                               "train_score": previous["train_score"], "test_net_pnl": 0.0,
                               "test_trades": 0, "skipped": "bankrupt"})
                continue
            best, best_score = None, None
            train_request = base.model_copy(update={"starting_equity": starting_equity})
            for candidate in candidates[family]:
                run = simulate_bars(bars[tr_lo:tr_hi], train_request, _plan(candidate, tr_lo, tr_hi, cache))
                score = _score(run["trades"], run["curve"], starting_equity, tax_rate)
                if best_score is None or score > best_score:
                    best, best_score = candidate, score
            fold_starting_equity = equity
            test_request = base.model_copy(update={"starting_equity": fold_starting_equity})
            run = simulate_bars(bars[te_lo:te_hi], test_request, _plan(best, te_lo, te_hi, cache))
            ending_equity = run["curve"][-1]["equity"] if run["curve"] else fold_starting_equity
            net = ending_equity - fold_starting_equity
            oos_trades.extend(run["trades"])
            equities.extend(point["equity"] for point in run["curve"])
            equity = ending_equity
            fold_net.append(net)
            fold_pnls.append([trade["net_pnl"] for trade in run["trades"]])
            total_costs += sum(run["totals"].values())
            chosen.append({"fold": fold["fold"], "train_start": fold["train_start"], "train_end": fold["train_end"],
                           "test_start": fold["test_start"], "test_end": fold["test_end"],
                           "variant": best["variant"], "profile_index": best["profile_index"],
                           "params": best["params"], "train_score": round(best_score, 6),
                           "test_net_pnl": round(net, 6), "test_trades": len(run["trades"])})
            # Release the GIL briefly between folds so live market streams, heartbeats, and HTTP requests never stall.
            time.sleep(0.002)
        if not folds:
            sessions = len(horizon_mod.session_groups(bars))
            notes.append(f"Not enough history: {sessions} sessions, a fold needs {fold_spec.train_sessions} train + "
                         f"{fold_spec.test_sessions} test sessions.")
        latest = chosen[-1] if chosen else None
        latest_candidate = (next(c for c in candidates[family] if c["variant"] == latest["variant"]
                                 and c["profile_index"] == latest["profile_index"]) if latest else None)
        distinct = len({(c["variant"], c["profile_index"]) for c in chosen})
        if len(chosen) > 1:
            notes.append(f"Train-only selection picked {distinct} distinct candidate(s) across {len(chosen)} folds; "
                         "params and exit_profile show the most recent fold's choice.")
        mt = multiple_testing([trade["net_pnl"] for trade in oos_trades], shown_trials)
        if mt["t_stat"] is not None:
            notes.append(f"Multiple testing: {shown_trials} candidates tried for this symbol and horizon; per-trade "
                         f"t = {mt['t_stat']:.2f}, expected best of {shown_trials} random candidates = "
                         f"{mt['expected_max_t']:.2f}, deflated t = {mt['deflated_t']:.2f} "
                         f"({'significant' if mt['significant'] else 'not significant'} after the haircut).")
        depth_message = _depth_note(depth, interval, len(oos_trades), gate)
        if depth_message:
            notes.append(depth_message)
        if spec.name == "swing":
            notes.append(SURVIVORSHIP_NOTE)
        low, high = spec.trades_per_year
        period = {"start": bars[folds[0]["test"][0]]["timestamp"] if folds else None,
                  "end": bars[folds[-1]["test"][1] - 1]["timestamp"] if folds else None}
        card = build_scorecard(
            symbol=symbol, horizon=spec.name, strategy=family,
            params=latest_candidate["params"] if latest_candidate else FAMILIES[family][0],
            exit_profile=latest_candidate["exit_profile"] if latest_candidate else None,
            interval=interval, interval_minutes=horizon_mod.INTERVAL_MINUTES[interval],
            oos_trades=oos_trades, oos_equities=equities, starting_equity=starting_equity,
            total_costs=total_costs, fold_net=fold_net, trials=shown_trials, period=period, gate=gate,
            tax_rate=tax_rate, notes=notes, cost_profile=profile.to_dict(), data_depth=depth)
        # Information only: buy-and-hold over exactly the OOS test bars (contiguous; see walk_forward_folds).
        card["benchmark"] = buy_hold_benchmark(
            symbol=symbol, horizon=spec.name, oos_bars=bars[folds[0]["test"][0]:folds[-1]["test"][1]] if folds else [],
            oos_trades=oos_trades, starting_equity=starting_equity, cost_profile=profile.to_dict(),
            strategy_net_after_tax=card["metrics"]["net_pnl_after_tax"], tax_rate=tax_rate)
        if folds and period["start"] and period["end"]:
            years = max((_parse(period["end"]) - _parse(period["start"])).days / 365.25, 1 / 365.25)
            per_year = len(oos_trades) / years
            if per_year < low / 4:
                card["notes"].append(f"Only about {per_year:.0f} trades per year; {spec.label} usually trades "
                                     f"{low}-{high} per symbol.")
        per_fold_tax = sum(item["tax"] for item in _taxes(fold_pnls, tax_rate))
        detail = {"key": result_key(symbol, spec.name, interval, family), "folds": chosen, "multiple_testing": mt,
                  "series_trials": series_trials, "bars": len(bars), "fingerprint": _fingerprint(bars),
                  "cost_profile": profile.to_dict(), "data_depth": depth,
                  "per_fold_tax_sum": per_fold_tax,
                  "expectancy_after_tax": (card["metrics"]["net_pnl_after_tax"] / card["metrics"]["trades"]
                                           if card["metrics"]["trades"] else None)}
        results.append({"scorecard": card, "detail": detail})
    return results


def _taxes(fold_pnls, rate):
    from .tax import per_fold
    return per_fold(fold_pnls, rate)


def _parse(timestamp):
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00"))


def result_key(symbol, horizon, interval, strategy):
    return f"{symbol}|{horizon}|{interval}|{strategy}"


def trial_count(horizon: str, intervals, families=None, *, max_exit_profiles=MAX_EXIT_PROFILES,
                max_candidates=MAX_CANDIDATES_PER_FAMILY) -> int:
    """All distinct candidate configurations evaluated for one (symbol, horizon)."""
    spec = get_horizon(horizon)
    families = tuple(families or HORIZON_FAMILIES[spec.name])
    per_interval = sum(len(candidates_for(f, spec.name, max_exit_profiles=max_exit_profiles,
                                          max_candidates=max_candidates)) for f in families)
    return per_interval * len(tuple(intervals))


# --------------------------------------------------------------------------- sweep

def _config(symbols, horizons, intervals, families, gate, tax_rate, starting_equity, fold_overrides,
            max_folds, fold_limits, max_exit_profiles, max_candidates, allow_short, request_overrides, cost_mode,
            profiles):
    return {"symbols": list(symbols), "horizons": list(horizons), "cost_mode": cost_mode,
            # The resolved per-symbol costs are part of the hash: a changed table or calibration re-runs.
            "cost_profiles": {symbol: {k: v for k, v in profile.to_dict().items() if k != "note"}
                              for symbol, profile in profiles.items()},
            "intervals": {h: list(v) for h, v in intervals.items()},
            "families": {h: list(v) for h, v in families.items()}, "gate": gate.to_dict(), "tax_rate": tax_rate,
            "starting_equity": starting_equity,
            "fold_overrides": {k: [v.train_sessions, v.test_sessions] for k, v in (fold_overrides or {}).items()},
            "max_folds": max_folds, "fold_limits": fold_limits, "max_exit_profiles": max_exit_profiles, "max_candidates": max_candidates,
            "allow_short": allow_short,
            "request_overrides": request_overrides or {}}


def _config_hash(config):
    return hashlib.sha256(json.dumps(config, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _load_checkpoint(path, config_hash):
    if not path or not Path(path).exists():
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data.get("done", {}) if data.get("config_hash") == config_hash else {}


def _write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    os.replace(temp, path)


def rank(scorecards: list[dict], details: dict[str, dict]) -> list[dict]:
    """Passing rows ranked by after-tax OOS expectancy per trade, fold consistency, then deflated t."""
    rows = []
    for card in scorecards:
        if not card["passed"]:
            continue
        key = result_key(card["symbol"], card["horizon"], card["interval"], card["strategy"])
        detail = details.get(key, {})
        metrics = card["metrics"]
        fraction = metrics["folds_positive"] / metrics["folds_total"] if metrics["folds_total"] else 0.0
        mt = detail.get("multiple_testing") or {}
        rows.append({"key": key, "symbol": card["symbol"], "horizon": card["horizon"], "interval": card["interval"],
                     "strategy": card["strategy"], "net_pnl_after_tax": metrics["net_pnl_after_tax"],
                     "expectancy_after_tax": detail.get("expectancy_after_tax"), "fold_fraction": fraction,
                     "deflated_t": mt.get("deflated_t"), "significant_after_trials": bool(mt.get("significant"))})
    rows.sort(key=lambda r: (-(r["expectancy_after_tax"] or 0.0), -r["fold_fraction"],
                             -(r["deflated_t"] if r["deflated_t"] is not None else -1e9), r["key"]))
    for position, row in enumerate(rows, 1):
        row["rank"] = position
    return rows


def run_sweep(symbols, horizons, *, bars_for, intervals: dict | None = None, families: dict | None = None,
              gate: GateConfig | dict | None = None, tax_rate: float = DEFAULT_TAX_RATE,
              starting_equity: float = 10_000.0, fold_overrides: dict | None = None,
              max_folds: int | None = None, max_exit_profiles: int = MAX_EXIT_PROFILES,
              max_candidates: int = MAX_CANDIDATES_PER_FAMILY, allow_short: bool = False,
              request_overrides: dict | None = None, checkpoint: str | Path | None = None,
              now: datetime | None = None, progress=None, cost_mode: str = "default",
              calibration_path: str | Path | None = None) -> dict:
    """Walk-forward sweep over symbols x horizons (x intervals x families). Synchronous and CPU-bound.

    bars_for(symbol, horizon, interval) -> list of engine bars (see horizons.load_bars). ``max_folds`` None
    uses each horizon's per-interval fold limit. ``cost_mode`` (default | flat | measured) picks each symbol's
    backend/costs.py profile once, before any series is evaluated. Returns
    {"generated_at", "config", "pass_bar", "tax_rate", "scorecards": [...], "details": {key: ...},
     "loads": {...}, "summary": {"total", "passed", "none_pass", "passed_after_haircut", "message",
     "ranked": [...], "trials": {symbol|horizon: n}}}."""
    gate = merge_gate(gate) if isinstance(gate, dict) or gate is None else gate.validated()
    tax_rate = validate_rate(tax_rate)
    symbols = [s.strip().upper() for s in symbols]
    specs = [get_horizon(h) for h in horizons]
    intervals = {spec.name: tuple((intervals or {}).get(spec.name) or spec.intervals) for spec in specs}
    families = {spec.name: tuple((families or {}).get(spec.name) or HORIZON_FAMILIES[spec.name]) for spec in specs}
    for spec in specs:
        bad = [i for i in intervals[spec.name] if i not in spec.intervals]
        if bad:
            raise ValueError(f"{spec.name} does not trade {', '.join(bad)} bars.")
    cost_mode = cost_mod.validate_mode(cost_mode)
    profiles = cost_mod.resolve_profiles(symbols, cost_mode, calibration_path=calibration_path, now=now,
                                         overrides=request_overrides)
    fold_limits = {spec.name: {i: (max_folds if max_folds is not None else spec.fold_limit(i))
                               for i in intervals[spec.name]} for spec in specs}
    config = _config(symbols, [s.name for s in specs], intervals, families, gate, tax_rate, starting_equity,
                     fold_overrides, max_folds, fold_limits, max_exit_profiles, max_candidates, allow_short,
                     request_overrides, cost_mode, profiles)
    config_hash = _config_hash(config)
    done = _load_checkpoint(checkpoint, config_hash)
    scorecards, details, loads, trials_by_key = [], {}, {}, {}
    for symbol in symbols:
        for spec in specs:
            unit = f"{symbol}|{spec.name}"
            trials = trial_count(spec.name, intervals[spec.name], families[spec.name],
                                 max_exit_profiles=max_exit_profiles, max_candidates=max_candidates)
            trials_by_key[unit] = trials
            series = {interval: bars_for(symbol, spec.name, interval) or [] for interval in intervals[spec.name]}
            prints = {interval: _fingerprint(bars[-MAX_BARS:]) for interval, bars in series.items()}
            cached = done.get(unit)
            if cached and cached.get("fingerprints") == prints:
                unit_results = cached["results"]
            else:
                unit_results = []
                for interval, bars in series.items():
                    unit_results.extend(evaluate_series(
                        symbol, spec.name, interval, bars, families=families[spec.name], gate=gate,
                        tax_rate=tax_rate, starting_equity=starting_equity,
                        fold_spec=(fold_overrides or {}).get(interval), max_folds=fold_limits[spec.name][interval],
                        max_exit_profiles=max_exit_profiles, max_candidates=max_candidates,
                        allow_short=allow_short, request_overrides=request_overrides, trials=trials,
                        cost_profile=profiles[symbol]))
                done[unit] = {"fingerprints": prints, "results": unit_results}
                if checkpoint:
                    _write_json(checkpoint, {"config_hash": config_hash, "done": done})
            for interval, bars in series.items():
                loads[f"{unit}|{interval}"] = {"bars": len(bars), "first": bars[0]["timestamp"] if bars else None,
                                              "last": bars[-1]["timestamp"] if bars else None}
            for item in unit_results:
                scorecards.append(item["scorecard"])
                details[item["detail"]["key"]] = item["detail"]
            if progress:
                progress(unit, unit_results)
    ranked = rank(scorecards, details)
    passed = sum(card["passed"] for card in scorecards)
    if not scorecards:
        message = "No results: no symbols or horizons were evaluated."
    elif not passed:
        message = (f"None of the {len(scorecards)} strategy results passed the bar out of sample after costs and "
                   f"{tax_rate:.0%} tax. Do not trade these strategies on this evidence.")
    else:
        survived = sum(row["significant_after_trials"] for row in ranked)
        message = (f"{passed} of {len(scorecards)} results passed the bar out of sample; {survived} of them stay "
                   "significant after the multiple-testing haircut.")
    return {
        "generated_at": (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "config": config, "config_hash": config_hash, "pass_bar": gate.to_dict(), "tax_rate": tax_rate,
        "cost_mode": cost_mode, "cost_profiles": {symbol: profile.to_dict() for symbol, profile in profiles.items()},
        "scorecards": scorecards, "details": details, "loads": loads,
        "summary": {"total": len(scorecards), "passed": passed, "none_pass": passed == 0,
                    "passed_after_haircut": sum(row["significant_after_trials"] for row in ranked),
                    "message": message, "ranked": ranked, "trials": trials_by_key},
    }


async def run_sweep_async(symbols, horizons, *, db_path=None, fetch: bool = False, intervals: dict | None = None,
                          lookback_days: dict | None = None, end=None, **options) -> dict:
    """Load bars through horizons.load_bars (cache only unless fetch=True), then run the sweep in a thread.
    ``lookback_days`` maps interval -> calendar days (validated against Schwab's depth)."""
    symbols = [s.strip().upper() for s in symbols]
    specs = [get_horizon(h) for h in horizons]
    loaded, statuses = {}, {}
    for symbol in symbols:
        for spec in specs:
            for interval in (intervals or {}).get(spec.name) or spec.intervals:
                result = await horizon_mod.load_bars(symbol, spec.name, interval, db_path=db_path, fetch=fetch,
                                                     lookback_days=(lookback_days or {}).get(interval), end=end)
                loaded[(symbol, spec.name, interval)] = result["bars"]
                statuses[f"{symbol}|{spec.name}|{interval}"] = {k: result[k] for k in (
                    "status", "message", "source", "start", "end", "depth_limited")}
    result = await asyncio.to_thread(run_sweep, symbols, [s.name for s in specs],
                                     bars_for=lambda s, h, i: loaded.get((s, h, i), []), intervals=intervals,
                                     **options)
    for key, status in statuses.items():
        result["loads"].setdefault(key, {}).update(status)
    return result


def results_table(result: dict) -> str:
    """Plain-text table of every row (passing or not), then the summary message."""
    header = (f"{'symbol':<6} {'horizon':<8} {'int':<4} {'strategy':<13} {'pass':<4} {'trades':>6} {'net':>10} "
              f"{'after tax':>10} {'PF':>5} {'maxDD%':>6} {'folds+':>6} {'defl t':>6}  failed checks")
    lines = [header, "-" * len(header)]
    for card in result["scorecards"]:
        m = card["metrics"]
        key = result_key(card["symbol"], card["horizon"], card["interval"], card["strategy"])
        mt = result["details"].get(key, {}).get("multiple_testing") or {}
        failed = ",".join(c["name"] for c in card["checks"] if not c["ok"]) or "-"
        pf = "inf" if m["profit_factor"] is None and m["trades"] else (
            "-" if m["profit_factor"] is None else f"{m['profit_factor']:.2f}")
        defl = "-" if mt.get("deflated_t") is None else f"{mt['deflated_t']:.2f}"
        lines.append(f"{card['symbol']:<6} {card['horizon']:<8} {card['interval']:<4} {card['strategy'][:13]:<13} "
                     f"{'YES' if card['passed'] else 'no':<4} {m['trades']:>6} {m['net_pnl']:>10.2f} "
                     f"{m['net_pnl_after_tax']:>10.2f} {pf:>5} {m['max_drawdown_pct']:>6.2f} "
                     f"{m['folds_positive']:>2}/{m['folds_total']:<3} {defl:>6}  {failed}")
    lines.append("")
    profiles = result.get("cost_profiles") or {}
    if profiles:
        lines.append(f"Costs assumed ({result.get('cost_mode', 'default')} mode): "
                     + "; ".join(f"{symbol} {p['half_spread_bps']:g}+{p['slippage_bps']:g} bp ({p['source']})"
                                 for symbol, p in profiles.items()))
    lines.append(result["summary"]["message"])
    return "\n".join(lines)
