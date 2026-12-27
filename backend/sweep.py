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
5. ``spy_benchmark`` is the risk-matched bar automatic selection uses (never part of ``passed``): SPY's daily
   returns over the same OOS sessions (first OOS open to last OOS close), scaled so their volatility equals the
   strategy's daily equity volatility, compounded from the same starting equity. The strategy must end strictly above.
6. The simulation follows the live rules (plan ``live_rules``): a completed bar in the +1 state enters while flat, a
   supplied quote the live gate would refuse blocks the entry, an exited ticker waits out risk.REENTRY_COOLDOWN, the
   position cap applies to the price paid, the ATR is ready on the same bar as risk.average_true_range and trailing
   stops use the ATR frozen at entry.
   ``entry_quotes`` counts entries on measured and assumed spreads, and refusals.
7. ``evidence_scope`` says what was tested: the rolling rule (each fold re-picks its settings on its own training
   data), on the stock, on one interval. The published settings are the latest fold's pick; their own out-of-sample
   folds are reported separately and are usually few. Option sizing, spreads and exits are not tested.

Costs: each symbol's half-spread and slippage come from backend/costs.py (``cost_mode``: default table,
flat 1.0 + 1.0 bp, or measured p75 spreads), resolved once per sweep BEFORE any result is computed. Every
scorecard records the ``cost_profile`` it used, and the config hash includes the cost mode and the
resolved values, so flat and calibrated runs never share a checkpoint.

Data depth: every scorecard carries ``data_depth`` (bars, sessions, OOS sessions, folds, provider depth).
When the trade count misses the bar and the series already spans most of what Schwab keeps for that
interval, the notes say plainly that history depth, not strategy quality, limited the result.

Search correction (documented rule: expected-maximum deflation, not a significance test):
* ``trials`` in every scorecard counts ALL distinct candidate configurations evaluated for that
  (symbol, horizon) across intervals and families, so the selection burden is visible.
* The gate already requires strictly more than half of the OOS folds to be profitable.
* Each result also gets a haircut: the per-trade OOS t-statistic minus the expected maximum of
  ``trials`` independent standard normals (Bailey and Lopez de Prado's approximation). A positive deflated t
  means "above the best expected from N random configurations". It is not significance at a stated error rate. A
  Bonferroni-adjusted p-value is reported too, for information. The haircut is reported and used for ranking; it does not change ``passed`` (the
  pass bar is the user's), but the summary counts how many passing rows survive it.
* Automatic selection searches every horizon of a symbol, so backend/recommend.py recomputes the haircut on read
  with ``symbol_trial_count`` (all horizons, and the largest search ever stored for the symbol). Only that
  symbol-wide deflated t makes a card eligible.

Ranking of passing rows: after-tax OOS expectancy per trade, then the positive-fold fraction, then the
deflated t. If nothing passes, ``summary["none_pass"]`` is True and the message says so plainly.

Compute is bounded (candidates per family, bars per series, folds) and deterministic. ``run_sweep``
is synchronous and CPU-bound: from async code use ``run_sweep_async``, which loads bars through
backend/horizons.py and calculates in a process of its own. Never call it inside a request handler.
Results can be checkpointed per (symbol, horizon) and resumed.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ProcessPoolExecutor
import hashlib
import json
import math
import os
import time
from datetime import UTC, datetime
from functools import lru_cache
from multiprocessing import get_context, parent_process
from pathlib import Path
from statistics import NormalDist, stdev
from threading import Thread

from . import horizons as horizon_mod
from .backtest import atr_series, regime_series, signal_series, simulate_bars, tax_scenarios
from .horizons import MAX_BARS, FoldSpec, get_horizon, horizon_request, walk_forward_folds
from . import costs as cost_mod
from .scorecard import DEFAULT_GATE, GateConfig, build_scorecard, buy_hold_benchmark, merge_gate
from .tax import DEFAULT_TAX_RATE, validate_rate
from .timeframes import EASTERN

# Raise when simulation or benchmark rules change: older checkpoints are then not reused, and cards tested under older
# rules need a refresh before automatic selection counts them (recommend.evidence_of).
ENGINE_RULES = 4
MIN_TRAIN_TRADES = 5
MAX_EXIT_PROFILES = 8
MAX_CANDIDATES_PER_FAMILY = 24
BENCHMARK_SYMBOL = "SPY"
MIN_BENCHMARK_SESSIONS = 20
MIN_BENCHMARK_COVERAGE = 0.95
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
    """Per-trade t-stat less the expected best t of ``trials`` random configurations ("expected_maximum" deflation).

    ``clears_hurdle`` means t is above that expected best. It is not significance at a stated error rate: with
    independent standard-normal trials the best of 544 random ones clears it about 43% of the time. The p-values assume
    independent trades and are reported for information only."""
    n = len(pnls)
    if n < 2:
        return {"method": "expected_maximum", "t_stat": None, "expected_max_t": round(expected_max_z(trials), 4),
                "deflated_t": None, "p_value": None, "p_bonferroni": None, "clears_hurdle": False, "trials": trials}
    mean = sum(pnls) / n
    sd = math.sqrt(sum((x - mean) ** 2 for x in pnls) / (n - 1))
    t = mean / sd * math.sqrt(n) if sd > 0 else (math.inf if mean > 0 else (-math.inf if mean < 0 else 0.0))
    t = max(min(t, 1e6), -1e6)
    p = 1 - NormalDist().cdf(t)
    e_max = expected_max_z(trials)
    return {"method": "expected_maximum", "t_stat": round(t, 4), "expected_max_t": round(e_max, 4),
            "deflated_t": round(t - e_max, 4), "p_value": p, "p_bonferroni": min(1.0, p * max(1, trials)),
            "clears_hurdle": t - e_max > 0, "trials": trials}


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
            "atrs": cache["atrs"][lo:hi], "exit_profile": candidate["exit_profile"], "live_rules": True}
    if cache.get("regimes") is not None:
        plan["regimes"] = cache["regimes"][lo:hi]
    return plan


def _series_cache(bars, families, request, interval: str | None = None):
    votes = {}
    for family in families:
        for variant, params in enumerate(family_variants(family, interval)):
            _, _, series = signal_series(family, bars, params, short=request.short, long=request.long)
            votes[(family, variant)] = series
    return {"votes": votes, "atrs": atr_series(bars, request.atr_period, live_rules=True), "regimes": regime_series(bars)}


def _fingerprint(bars):
    """Hash of every input the simulation reads, so a corrected price or quote is new evidence."""
    if not bars:
        return "empty"
    digest = hashlib.sha256()
    for bar in bars:
        digest.update(repr(tuple(bar.get(key) for key in (
            "timestamp", "open", "high", "low", "close", "volume", "bid", "ask"))).encode())
    return digest.hexdigest()[:16]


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


def _session_prices(bars: list[dict] | None) -> dict:
    """{Eastern session date: (first open, last close)} for a bar series."""
    bars = bars or []
    return {_session_date(bars[lo]): (bars[lo]["open"], bars[hi - 1]["close"])
            for lo, hi in horizon_mod.session_groups(bars)}


def _session_date(bar):
    return _parse(bar["timestamp"]).astimezone(EASTERN).date()


def spy_benchmark(day_equity: list[tuple], starting_equity: float, spy_bars: list[dict] | None = None, *,
                  prices: dict | None = None) -> dict:
    """SPY scaled to the strategy's own risk over the same out-of-sample sessions.

    ``day_equity`` is [(session date, closing equity)] in order. SPY's daily returns are multiplied by
    k = stdev(strategy daily returns) / stdev(SPY daily returns), so both paths have the same daily volatility, then
    compounded from ``starting_equity``. The scaled SPY pays no costs or financing. ``beats`` compares net P&L; the
    flat tax is the same increasing function of net for both, so it cannot change the order of two gains.

    Both sides start at the first out-of-sample open (the strategy holds nothing before it, so earlier SPY bars are
    ignored) and end at the last close. SPY must have both end sessions. When it misses a session in between, the move
    across the gap is one longer sample for both sides, so no P&L is dropped from either.
    Too few sessions, thin SPY coverage or a flat strategy gives status "unavailable" and ``beats`` None."""
    prices = _session_prices(spy_bars) if prices is None else prices
    shared = [(day, equity) for day, equity in day_equity if day in prices]
    out = {"symbol": BENCHMARK_SYMBOL, "status": "unavailable", "sessions": len(shared),
           "missing_sessions": len(day_equity) - len(shared), "scale": None,
           "net_pnl": None, "unscaled_net_pnl": None, "strategy_net_pnl": None, "beats": None}
    if len(shared) < MIN_BENCHMARK_SESSIONS or len(shared) < MIN_BENCHMARK_COVERAGE * len(day_equity):
        return dict(out, reason=f"SPY history covers {len(shared)} of {len(day_equity)} out-of-sample sessions.")
    for label, index in (("first", 0), ("last", -1)):
        if day_equity[index][0] not in prices:
            return dict(out, reason=f"SPY history misses the {label} out-of-sample session ({day_equity[index][0]}).")
    own, market = [], []
    equity, price = starting_equity, prices[shared[0][0]][0]
    for day, value in shared:
        own.append(value / equity - 1 if equity > 0 else 0.0)
        market.append(prices[day][1] / price - 1)
        equity, price = value, prices[day][1]
    risk, spy_risk = stdev(own), stdev(market)
    if risk <= 1e-12 or spy_risk <= 1e-12:
        return dict(out, reason="No daily variation to match.")
    scale, matched, plain = risk / spy_risk, starting_equity, starting_equity
    for change in market:
        matched *= max(0.0, 1 + scale * change)
        plain *= 1 + change
    net, bench = shared[-1][1] - starting_equity, matched - starting_equity
    return dict(out, status="ok", scale=round(scale, 6), net_pnl=round(bench, 6),
                unscaled_net_pnl=round(plain - starting_equity, 6), strategy_net_pnl=round(net, 6),
                beats=net > bench + 1e-6)


def evaluate_series(symbol: str, horizon: str, interval: str, bars: list[dict], *, families=None,
                    gate: GateConfig = DEFAULT_GATE, tax_rate: float = DEFAULT_TAX_RATE,
                    starting_equity: float = 10_000.0, fold_spec: FoldSpec | None = None,
                    max_folds: int | None = None, max_exit_profiles: int = MAX_EXIT_PROFILES,
                    max_candidates: int = MAX_CANDIDATES_PER_FAMILY, allow_short: bool = False,
                    request_overrides: dict | None = None, trials: int | None = None,
                    cost_mode: str = "default", cost_profile: "cost_mod.CostProfile | None" = None,
                    spy_bars: list[dict] | None = None) -> list[dict]:
    """Walk-forward results for one (symbol, horizon, interval) series: one entry per family,
    {"scorecard", "detail"}. ``trials`` overrides the trial count shown (the sweep passes the total
    for the symbol and horizon); by default it is this series' own candidate count. ``max_folds`` None
    uses the horizon's per-interval fold limit. Costs: ``cost_profile`` (resolved by the caller) or the
    symbol's profile for ``cost_mode``; explicit cost fields in ``request_overrides`` win and are recorded.
    ``spy_bars`` are SPY's bars for the same horizon and interval (spy_benchmark)."""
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
    fingerprint = _fingerprint(bars)
    session_ends = [(hi - 1, _session_date(bars[lo])) for lo, hi in horizon_mod.session_groups(bars)] if folds else []
    spy_prices = _session_prices(spy_bars) if folds else {}
    results = []
    for family in families:
        oos_trades, equities, fold_net, fold_pnls, total_costs, chosen = [], [starting_equity], [], [], 0.0, []
        equity = starting_equity
        notes, day_equity, entry_quotes = [], [], {"recorded": 0, "assumed": 0, "refused": 0}
        for fold in folds:
            tr_lo, tr_hi = fold["train"]
            te_lo, te_hi = fold["test"]
            if equity <= 0:
                # Capital is ruined. Preserve the actual (non-positive) curve and count later
                # walk-forward folds as flat instead of silently restarting them with one dollar.
                previous = chosen[-1]
                equities.append(equity)
                day_equity.extend((day, equity) for end, day in session_ends if te_lo <= end < te_hi)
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
            day_equity.extend((day, run["curve"][end - te_lo]["equity"]) for end, day in session_ends
                              if te_lo <= end < te_hi)
            for kind, count in run.get("entry_quotes", {}).items():
                entry_quotes[kind] += count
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
                         f"({'above' if mt['clears_hurdle'] else 'not above'} the expected best; this is not a "
                         "significance test).")
        depth_message = _depth_note(depth, interval, len(oos_trades), gate)
        if depth_message:
            notes.append(depth_message)
        if spec.name == "swing":
            notes.append(SURVIVORSHIP_NOTE)
        entered = entry_quotes["recorded"] + entry_quotes["assumed"]
        if entered:
            notes.append(f"Spreads: {entry_quotes['assumed']} of {entered} entries used the assumed spread "
                         f"({profile.half_spread_bps:g} bp half-spread, {profile.source}) because their bars carry no "
                         f"quote; {entry_quotes['refused']} entries were refused for a measured spread over the "
                         f"{spec.name} cap.")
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
            tax_rate=tax_rate, notes=notes, cost_profile=profile.to_dict(), data_depth=depth,
            oos_daily_equities=[equity for _, equity in day_equity], cash_annual_rate=base.cash_annual_rate,
            ltcg_tax_rate=base.ltcg_tax_rate)
        # Information only: buy-and-hold over exactly the OOS test bars (contiguous; see walk_forward_folds).
        card["benchmark"] = buy_hold_benchmark(
            symbol=symbol, horizon=spec.name, oos_bars=bars[folds[0]["test"][0]:folds[-1]["test"][1]] if folds else [],
            oos_trades=oos_trades, starting_equity=starting_equity, cost_profile=profile.to_dict(),
            strategy_net_after_tax=card["metrics"]["net_pnl_after_tax"], tax_rate=tax_rate, ltcg_tax_rate=base.ltcg_tax_rate)
        card["engine_rules"] = ENGINE_RULES
        card["entry_quotes"] = entry_quotes
        same = [c for c in chosen if (c["variant"], c["profile_index"]) == (latest["variant"], latest["profile_index"])]
        fold_trades = [c["test_trades"] for c in same if c["test_trades"] > 0]
        published_trades = sum(fold_trades)
        card["evidence_scope"] = {
            "scope": "rolling_rule", "instrument": "stock", "interval": interval, "folds": len(chosen),
            "variants": distinct, "published_variant": {
                "folds": len(same), "trades": published_trades, "trade_folds": len(fold_trades),
                "largest_fold_share": max(fold_trades) / published_trades if published_trades else None,
                "net_pnl": round(sum(c["test_net_pnl"] for c in same), 6)}}
        card["spy_benchmark"] = spy_benchmark(day_equity, starting_equity, prices=spy_prices)
        if card["spy_benchmark"]["status"] == "ok":
            card["spy_benchmark"]["tax_scenarios"] = tax_scenarios(card["spy_benchmark"]["net_pnl"], tax_rate, base.ltcg_tax_rate)
        if folds and period["start"] and period["end"]:
            years = max((_parse(period["end"]) - _parse(period["start"])).days / 365.25, 1 / 365.25)
            per_year = len(oos_trades) / years
            if per_year < low / 4:
                card["notes"].append(f"Only about {per_year:.0f} trades per year; {spec.label} usually trades "
                                     f"{low}-{high} per symbol.")
        per_fold_tax = sum(item["tax"] for item in _taxes(fold_pnls, tax_rate))
        detail = {"key": result_key(symbol, spec.name, interval, family), "folds": chosen, "multiple_testing": mt,
                  "series_trials": series_trials, "searched": len(candidates[family]), "bars": len(bars), "fingerprint": fingerprint,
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


@lru_cache(maxsize=1)
def _declared_search() -> dict:
    """{(horizon, interval, family): configurations} of the default sweep."""
    return {(name, interval, family): len(candidates_for(family, name, interval=interval))
            for name, spec in horizon_mod.HORIZONS.items() for interval in spec.intervals
            for family in HORIZON_FAMILIES[name]}


def symbol_trial_count(searched: dict | None = None, horizon_totals: dict | None = None) -> int:
    """Configurations searched for one symbol across every horizon, interval and family.

    Automatic selection picks the best of all of them, so that is the count its haircut must use. The default grid is
    the floor. ``searched`` {(horizon, interval, family): most ever tried} and ``horizon_totals`` {horizon: most ever
    tried, from cards stored without the split} raise it (recommend.symbol_trials reads both)."""
    counts = dict(_declared_search())
    for key, tried in (searched or {}).items():
        counts[key] = max(counts.get(key, 0), int(tried or 0))
    totals = {}
    for (horizon, _, _), tried in counts.items():
        totals[horizon] = totals.get(horizon, 0) + tried
    for horizon, tried in (horizon_totals or {}).items():
        totals[horizon] = max(totals.get(horizon, 0), int(tried or 0))
    return sum(totals.values())


def searches(scorecards: list[dict], details: dict[str, dict]) -> list[tuple]:
    """(symbol, horizon, interval, strategy, configurations tried, the horizon's total) per card of one sweep."""
    rows = []
    for card in scorecards:
        key = (card["symbol"], card["horizon"], card["interval"], card["strategy"])
        detail = details.get(result_key(*key)) or {}
        rows.append((*key, detail.get("searched"), (detail.get("multiple_testing") or {}).get("trials")))
    return rows


def symbol_trial_counts(rows) -> dict[str, int]:
    """{symbol: symbol_trial_count} over ``searches`` rows from any number of sweeps, keeping the largest of each."""
    searched, totals = {}, {}
    for symbol, horizon, interval, strategy, tried, total in rows:
        for known, key, value in ((searched.setdefault(symbol, {}), (horizon, interval, strategy), tried),
                                  (totals.setdefault(symbol, {}), horizon, total)):
            known[key] = max(known.get(key, 0), int(value or 0))
    return {symbol: symbol_trial_count(searched[symbol], totals[symbol]) for symbol in searched}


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
            "allow_short": allow_short, "engine_rules": ENGINE_RULES,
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


def rank(scorecards: list[dict], details: dict[str, dict], trials: dict[str, int] | None = None) -> list[dict]:
    """Passing rows ranked by after-tax OOS expectancy per trade, fold consistency, then deflated t. ``auto_eligible``
    is the same verdict recommend.evidence_of gives the stored card. ``trials`` {symbol: search count} includes stored
    sweeps (recommend.settle_summary); without it only this sweep's own search counts."""
    from .recommend import evidence_of
    trials = trials or symbol_trial_counts(searches(scorecards, details))
    rows = []
    for card in scorecards:
        if not card["passed"]:
            continue
        key = result_key(card["symbol"], card["horizon"], card["interval"], card["strategy"])
        detail = details.get(key, {})
        metrics = card["metrics"]
        fraction = metrics["folds_positive"] / metrics["folds_total"] if metrics["folds_total"] else 0.0
        mt = detail.get("multiple_testing") or {}
        verdict = evidence_of(card, detail, trials.get(card["symbol"]))
        rows.append({"key": key, "symbol": card["symbol"], "horizon": card["horizon"], "interval": card["interval"],
                     "strategy": card["strategy"], "net_pnl_after_tax": metrics["net_pnl_after_tax"],
                     "expectancy_after_tax": detail.get("expectancy_after_tax"), "fold_fraction": fraction,
                     "deflated_t": mt.get("deflated_t"),
                     **{name: verdict[name] for name in ("auto_eligible", "evidence", "clears_search_hurdle",
                                                         "symbol_trials", "search_hurdle_t")}})
    rows.sort(key=lambda r: (-(r["expectancy_after_tax"] or 0.0), -r["fold_fraction"],
                             -(r["deflated_t"] if r["deflated_t"] is not None else -1e9), r["key"]))
    for position, row in enumerate(rows, 1):
        row["rank"] = position
    return rows


def summarize(scorecards: list[dict], details: dict[str, dict], tax_rate: float,
              trials: dict[str, int] | None = None) -> dict:
    """The sweep summary's counts, message and ranking; ``trials`` as in ``rank``."""
    ranked = rank(scorecards, details, trials)
    passed = sum(card["passed"] for card in scorecards)
    survived = sum(row["auto_eligible"] for row in ranked)
    if not scorecards:
        message = "No results: no symbols or horizons were evaluated."
    elif not passed:
        message = (f"None of the {len(scorecards)} strategy results passed the bar out of sample after costs and "
                   f"{tax_rate:.0%} tax. Do not trade these strategies on this evidence.")
    else:
        message = (f"{passed} of {len(scorecards)} results passed the base bar out of sample; {survived} of them also "
                   "clear the search hurdle and beat SPY at the same risk.")
    return {"total": len(scorecards), "passed": passed, "none_pass": passed == 0, "passed_after_haircut": survived,
            "message": message, "ranked": ranked}


def run_sweep(symbols, horizons, *, bars_for, intervals: dict | None = None, families: dict | None = None,
              gate: GateConfig | dict | None = None, tax_rate: float = DEFAULT_TAX_RATE,
              starting_equity: float = 10_000.0, fold_overrides: dict | None = None,
              max_folds: int | None = None, max_exit_profiles: int = MAX_EXIT_PROFILES,
              max_candidates: int = MAX_CANDIDATES_PER_FAMILY, allow_short: bool = False,
              request_overrides: dict | None = None, checkpoint: str | Path | None = None,
              now: datetime | None = None, progress=None, cost_mode: str = "default",
              calibration_path: str | Path | None = None, evaluate=None) -> dict:
    """Walk-forward sweep over symbols x horizons (x intervals x families). Synchronous and CPU-bound.
    ``evaluate`` stands in for evaluate_series (run_sweep_async runs it in another process).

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
    evaluate = evaluate or evaluate_series
    done = _load_checkpoint(checkpoint, config_hash)
    scorecards, details, loads, trials_by_key = [], {}, {}, {}
    for symbol in symbols:
        for spec in specs:
            unit = f"{symbol}|{spec.name}"
            trials = trial_count(spec.name, intervals[spec.name], families[spec.name],
                                 max_exit_profiles=max_exit_profiles, max_candidates=max_candidates)
            trials_by_key[unit] = trials
            series = {interval: bars_for(symbol, spec.name, interval) or [] for interval in intervals[spec.name]}
            spy = {interval: bars if symbol == BENCHMARK_SYMBOL else bars_for(BENCHMARK_SYMBOL, spec.name, interval) or []
                   for interval, bars in series.items()}
            prints = {interval: _fingerprint(bars[-MAX_BARS:]) + "|" + _fingerprint(spy[interval][-MAX_BARS:])
                      for interval, bars in series.items()}
            cached = done.get(unit)
            if cached and cached.get("fingerprints") == prints:
                unit_results = cached["results"]
            else:
                unit_results = []
                for interval, bars in series.items():
                    unit_results.extend(evaluate(
                        symbol, spec.name, interval, bars, families=families[spec.name], gate=gate,
                        tax_rate=tax_rate, starting_equity=starting_equity,
                        fold_spec=(fold_overrides or {}).get(interval), max_folds=fold_limits[spec.name][interval],
                        max_exit_profiles=max_exit_profiles, max_candidates=max_candidates,
                        allow_short=allow_short, request_overrides=request_overrides, trials=trials,
                        cost_profile=profiles[symbol], spy_bars=spy[interval]))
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
    return {
        "generated_at": (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "config": config, "config_hash": config_hash, "pass_bar": gate.to_dict(), "tax_rate": tax_rate,
        "cost_mode": cost_mode, "cost_profiles": {symbol: profile.to_dict() for symbol, profile in profiles.items()},
        "scorecards": scorecards, "details": details, "loads": loads,
        "summary": {**summarize(scorecards, details, tax_rate), "trials": trials_by_key},
    }


def _step_back():
    """Runs in the calculating process: the app and its automation go first, and it ends when the app is gone."""
    if hasattr(os, "nice"):
        os.nice(10)
    app = parent_process()
    Thread(target=lambda: (app.join(), os._exit(1)), daemon=True).start()


async def run_sweep_async(symbols, horizons, *, db_path=None, fetch: bool = False, intervals: dict | None = None,
                          lookback_days: dict | None = None, end=None, **options) -> dict:
    """Load bars through horizons.load_bars (cache only unless fetch=True), then run the sweep in a thread and its
    calculation in a process of its own: in a thread of the app it held the interpreter, and every page waited for it.
    ``lookback_days`` maps interval -> calendar days (validated against Schwab's depth). The summary also
    counts the searches stored in that database, so a printed verdict matches the stored cards."""
    symbols = [s.strip().upper() for s in symbols]
    specs = [get_horizon(h) for h in horizons]
    loaded, statuses = {}, {}
    # SPY is always loaded for the risk-matched benchmark; it is only reported in ``loads`` when it was asked for.
    for symbol in dict.fromkeys([*symbols, BENCHMARK_SYMBOL]):
        for spec in specs:
            for interval in (intervals or {}).get(spec.name) or spec.intervals:
                result = await horizon_mod.load_bars(symbol, spec.name, interval, db_path=db_path, fetch=fetch,
                                                     lookback_days=(lookback_days or {}).get(interval), end=end)
                loaded[(symbol, spec.name, interval)] = result["bars"]
                if symbol not in symbols:
                    continue
                statuses[f"{symbol}|{spec.name}|{interval}"] = {k: result[k] for k in (
                    "status", "message", "source", "start", "end", "depth_limited")}
    pool = ProcessPoolExecutor(1, mp_context=get_context("spawn"), initializer=_step_back)
    try:
        result = await asyncio.to_thread(run_sweep, symbols, [s.name for s in specs],
                                         bars_for=lambda s, h, i: loaded.get((s, h, i), []), intervals=intervals,
                                         evaluate=lambda *args, **kwargs: pool.submit(evaluate_series, *args, **kwargs).result(),
                                         **options)
    finally:            # also when the app stops: the thread above ends with its process
        pool.kill_workers() if hasattr(pool, "kill_workers") else pool.shutdown(wait=False, cancel_futures=True)
    for key, status in statuses.items():
        result["loads"].setdefault(key, {}).update(status)
    from .history import default_db_path
    from .recommend import settle_stored
    await asyncio.to_thread(settle_stored, db_path or default_db_path(), result)
    return result


def results_table(result: dict) -> str:
    """Plain-text table of every row (passing or not), then what the verdict columns mean and the summary message."""
    header = (f"{'symbol':<6} {'horizon':<8} {'int':<4} {'strategy':<13} {'base':<4} {'full':<4} {'trades':>6} "
              f"{'net':>10} {'after tax':>10} {'PF':>5} {'maxDD%':>6} {'folds+':>6} {'hz defl t':>9}  failed base checks")
    eligible = {row["key"] for row in result["summary"]["ranked"] if row["auto_eligible"]}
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
                     f"{'YES' if card['passed'] else 'no':<4} {'YES' if key in eligible else 'no':<4} "
                     f"{m['trades']:>6} {m['net_pnl']:>10.2f} "
                     f"{m['net_pnl_after_tax']:>10.2f} {pf:>5} {m['max_drawdown_pct']:>6.2f} "
                     f"{m['folds_positive']:>2}/{m['folds_total']:<3} {defl:>9}  {failed}")
    lines += ["", "base = the owner's base bar. full = also clears the search hurdle for every configuration tried on the "
                  "symbol and beats SPY at the same risk; only these are eligible for automatic selection.",
              "hz defl t = t less the best expected from this horizon's own candidates, which is a lower hurdle than the "
              "symbol-wide one behind 'full'."]
    profiles = result.get("cost_profiles") or {}
    if profiles:
        lines.append(f"Costs assumed ({result.get('cost_mode', 'default')} mode): "
                     + "; ".join(f"{symbol} {p['half_spread_bps']:g}+{p['slippage_bps']:g} bp ({p['source']})"
                                 for symbol, p in profiles.items()))
    lines.append(result["summary"]["message"])
    return "\n".join(lines)
