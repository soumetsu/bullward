"""Causal Historical Automation Testing Lab (Prompt 98).

Runs Bullward's trading strategies (Legacy High-Risk Intraday, Active Multi-Sleeve, Auto-Select,
individual/combined registry strategies, and modeled-chain Options simulation) over cached Schwab
historical bars (1m, 5m, 15m, 30m, 1d) with strict zero-lookahead isolation:

* Every signal, indicator, sizing check, and AI prompt sees ONLY ``CausalSlice(as_of)`` (bars and
  news stamped ``<= as_of``).
* Entries fill at the next bar's open plus friction (``backend/costs.py``); stops, trims, and targets
  evaluate via ``backend/exits.py`` with pessimistic stop-before-target intrabar ordering.
* Supports Single-Day Batch runs (1 market day per run across N sessions), Multi-Day windows, and
  Walk-Forward blocks, with Non-AI multi-process parallelism (``spawn`` ProcessPoolExecutor up to 12
  workers for 16-core/32 GB hosts), AI-assisted mode (DeepSeek + OpenAI with Blind-Date masking),
  and Paired A/B comparisons with counterfactual veto tracking.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time as dtime, timedelta
import json
import logging
import math
import multiprocessing
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any
from uuid import uuid4

from . import costs, exits, legacy_intraday, multi_sleeve, risk, signal_core, signal_params, universe
from .backtest import atr_series, daily_ratio_metrics, max_drawdown
from .horizons import to_engine_bars
from .paper import stamp, transaction
from .sim_lab_ai import CausalAIAdvisor, SimStrategyTriage
from .timeframes import EASTERN, INTERVAL_MINUTES, session_bounds

log = logging.getLogger("bullward.sim_lab")

MAX_WORKERS = min(12, max(1, (os.cpu_count() or 4) - 2))
DEFAULT_WORKERS = min(8, MAX_WORKERS)
SUPPORTED_INTERVALS = ("1m", "5m", "15m", "30m", "1h", "1d")
SUPPORTED_ENGINES = ("legacy_intraday", "multi_sleeve", "single_strategy", "auto_select", "options_sim")
SUPPORTED_GRANULARITIES = ("single_day", "multi_day", "walk_forward")
SUPPORTED_AI_MODES = ("none", "ai", "paired_ab")
MAX_RUNS_PER_EXPERIMENT = 120
MAX_SYMBOLS_PER_EXPERIMENT = 40
MAX_ACTIVE_EXPERIMENTS = 2
WARMUP_BARS = {"1m": 320, "5m": 260, "15m": 220, "30m": 180, "1h": 160, "1d": 280}
_SEC_FEE = 27.80  # per $1M sell notional
_TAF_PER_SHARE = 0.000166
_TAF_MAX = 8.30

# Active background cancel events by experiment_id (process-local).
_active_lock = threading.Lock()
_cancel_events: dict[str, threading.Event] = {}
_active_threads: dict[str, threading.Thread] = {}
_coverage_cache: dict[tuple[str, float], tuple[float, dict[str, Any]]] = {}


class SimLabError(ValueError):
    """Invalid simulation request or insufficient cached historical data."""


def _reader(db_path: Path):
    conn = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return closing(conn)


def system_headroom() -> dict[str, Any]:
    cpus = os.cpu_count() or 4
    mem_total_gb = None
    mem_avail_gb = None
    try:
        info = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as handle:
            for line in handle:
                parts = line.split()
                if len(parts) >= 2:
                    info[parts[0].rstrip(":")] = int(parts[1])
        if "MemTotal" in info:
            mem_total_gb = round(info["MemTotal"] / (1024 * 1024), 1)
        if "MemAvailable" in info:
            mem_avail_gb = round(info["MemAvailable"] / (1024 * 1024), 1)
    except OSError:
        pass
    return {
        "cpu_count": cpus,
        "recommended_workers": DEFAULT_WORKERS,
        "max_workers": MAX_WORKERS,
        "mem_total_gb": mem_total_gb,
        "mem_available_gb": mem_avail_gb,
    }


def coverage(db_path: Path) -> dict[str, Any]:
    """Summarize cached historical bars across intervals and symbols (read-only, short TTL cache)."""
    resolved = Path(db_path).resolve()
    mtime = resolved.stat().st_mtime if resolved.exists() else 0.0
    now_s = datetime.now(UTC).timestamp()
    cache_key = (str(resolved), mtime)
    hit = _coverage_cache.get(cache_key)
    if hit and (now_s - hit[0]) < 60.0:
        return hit[1]
    intervals: dict[str, dict[str, Any]] = {}
    symbols_by_interval: dict[str, list[dict[str, Any]]] = defaultdict(list)
    with _reader(db_path) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='history_bars'").fetchone():
            for row in conn.execute(
                """SELECT interval, symbol, COUNT(*) AS bars, MIN(ts_ms) AS first_ms, MAX(ts_ms) AS last_ms
                   FROM history_bars WHERE source = 'schwab'
                   GROUP BY interval, symbol ORDER BY interval, symbol"""
            ):
                iv = row["interval"]
                first_d = datetime.fromtimestamp(row["first_ms"] / 1000, UTC).date().isoformat()
                last_d = datetime.fromtimestamp(row["last_ms"] / 1000, UTC).date().isoformat()
                symbols_by_interval[iv].append({
                    "symbol": row["symbol"], "bars": row["bars"], "start": first_d, "end": last_d,
                })
    for iv, items in symbols_by_interval.items():
        intervals[iv] = {
            "symbol_count": len(items),
            "total_bars": sum(x["bars"] for x in items),
            "earliest": min(x["start"] for x in items),
            "latest": max(x["end"] for x in items),
            "symbols": items,
        }
    presets = {
        "spy_qqq": list(universe.SPY_QQQ_SYMBOLS),
        "curated": list(universe.CURATED_SYMBOLS),
        "multi_sleeve": list(getattr(universe, "MULTI_SLEEVE_SYMBOLS", universe.CURATED_SYMBOLS)),
    }
    payload = {
        "intervals": intervals,
        "presets": presets,
        "engines": list(SUPPORTED_ENGINES),
        "strategies": signal_core.runnable_strategies(),
        "intraday_playbooks": list(legacy_intraday.PLAYBOOK_STRATEGIES.values()),
        "trim_presets": list(getattr(exits, "TRIM_PRESETS", {"default": {}}).keys()),
        "system": system_headroom(),
    }
    _coverage_cache.clear()
    _coverage_cache[cache_key] = (now_s, payload)
    return payload


# --------------------------------------------------------------------------- Causal bar store

def _bar_ms(bar: dict[str, Any]) -> int:
    if "ts_ms" in bar and bar["ts_ms"]:
        return int(bar["ts_ms"])
    dt = datetime.fromisoformat(str(bar["timestamp"]).replace("Z", "+00:00"))
    return int(dt.timestamp() * 1000)


def _bar_et_date(bar: dict[str, Any]) -> date:
    dt = datetime.fromisoformat(str(bar["timestamp"]).replace("Z", "+00:00"))
    return dt.astimezone(EASTERN).date()


def _bar_close_dt(open_dt: datetime, interval: str, bounds: tuple[datetime, datetime] | None) -> datetime:
    """Return the exact causal availability timestamp when bar OHLC/close is known."""
    if interval == "1d":
        return bounds[1] if bounds else (open_dt + timedelta(hours=6, minutes=30))
    step_min = INTERVAL_MINUTES.get(interval, 15)
    end_dt = open_dt + timedelta(minutes=step_min)
    return min(end_dt, bounds[1]) if bounds else end_dt


def _option_scale_out(stop_pct: float, trim_preset: str | None, *, trim_early: bool = False) -> tuple[tuple[float, float], ...]:
    """Map trim_preset (+ optional AI trim_early) into R-multiple staged option scale-out levels."""
    eff = "conservative_lock" if trim_early else (trim_preset or "balanced_runner")
    if eff == "fixed_tp":
        return ()
    sp = max(0.05, float(stop_pct))
    if eff == "conservative_lock":
        return ((0.20 / sp, 0.45), (0.45 / sp, 0.35))
    if eff == "aggressive_runner":
        return ((0.45 / sp, 0.30), (0.85 / sp, 0.35))
    return ((0.30 / sp, 0.40), (0.65 / sp, 0.35))


def _normalize_interval_query(interval: str) -> tuple[str, int]:
    """Return (stored_interval, aggregate_factor) so 1h can build cleanly from cached 15m/30m bars if 1h isn't stored."""
    if interval == "1h":
        return "30m", 2
    return interval, 1


def _aggregate_factor_bars(bars: list[dict[str, Any]], factor: int, target_interval: str) -> list[dict[str, Any]]:
    if factor <= 1 or not bars:
        return bars
    step_min = INTERVAL_MINUTES.get(target_interval, 60)
    grouped: dict[tuple[date, int], list[dict[str, Any]]] = defaultdict(list)
    for b in bars:
        dt = datetime.fromisoformat(b["timestamp"].replace("Z", "+00:00"))
        et = dt.astimezone(EASTERN)
        bounds = session_bounds(et.date())
        if not bounds or not (bounds[0] <= dt < bounds[1]):
            continue
        bucket_idx = int((dt - bounds[0]).total_seconds() // (step_min * 60))
        grouped[(et.date(), bucket_idx)].append(b)
    out = []
    for (day, idx), chunk in sorted(grouped.items()):
        bounds = session_bounds(day)
        start = bounds[0] + timedelta(minutes=idx * step_min)
        end_expected = min(start + timedelta(minutes=step_min), bounds[1])
        expected_min = max(1, int(round((end_expected - start).total_seconds() / 60.0)))
        sub_min = max(1, step_min // factor)
        expected_chunks = max(1, int(math.ceil(expected_min / sub_min)))
        if len(chunk) < expected_chunks:
            continue  # drop incomplete partial hourly buckets so signals only see complete bars
        vols = [c.get("volume") for c in chunk]
        out.append({
            "timestamp": start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "ts_ms": int(start.timestamp() * 1000),
            "open": chunk[0]["open"],
            "high": max(c["high"] for c in chunk),
            "low": min(c["low"] for c in chunk),
            "close": chunk[-1]["close"],
            "volume": None if any(v is None for v in vols) else sum(vols),
            "ended": True,
            "observed_minutes": expected_min,
            "expected_minutes": expected_min,
        })
    return out


def load_bars_bundle(
    db_path: Path,
    symbols: list[str],
    interval: str,
    start_date: date,
    end_date: date,
) -> dict[str, list[dict[str, Any]]]:
    """Read-only load of Schwab historical bars (plus warm-up history prior to ``start_date``) for ``symbols`` + SPY."""
    wanted = list(dict.fromkeys([*(str(s).strip().upper() for s in symbols if str(s).strip()), "SPY"]))
    stored_iv, factor = _normalize_interval_query(interval)
    warmup_days = 440 if interval == "1d" else 35
    open_dt = datetime(start_date.year, start_date.month, start_date.day, tzinfo=UTC) - timedelta(days=warmup_days)
    close_dt = datetime(end_date.year, end_date.month, end_date.day, tzinfo=UTC) + timedelta(days=2)
    open_ms, close_ms = int(open_dt.timestamp() * 1000), int(close_dt.timestamp() * 1000)

    bundle: dict[str, list[dict[str, Any]]] = {}
    with _reader(db_path) as conn:
        for sym in wanted:
            rows = [dict(r) for r in conn.execute(
                """SELECT ts_ms, open, high, low, close, volume FROM history_bars
                   WHERE symbol = ? AND interval = ? AND source = 'schwab' AND session = 'regular'
                     AND ts_ms >= ? AND ts_ms <= ?
                   ORDER BY ts_ms""",
                (sym, stored_iv, open_ms, close_ms),
            )]
            if not rows and stored_iv == "30m":
                rows = [dict(r) for r in conn.execute(
                    """SELECT ts_ms, open, high, low, close, volume FROM history_bars
                       WHERE symbol = ? AND interval = '15m' AND source = 'schwab' AND session = 'regular'
                         AND ts_ms >= ? AND ts_ms <= ?
                       ORDER BY ts_ms""",
                    (sym, open_ms, close_ms),
                )]
                eff_factor = 4
            else:
                eff_factor = factor
            if not rows:
                continue
            eng = to_engine_bars(rows, stored_iv if eff_factor == 1 else ("15m" if eff_factor == 4 else stored_iv))
            for item in eng:
                item["ts_ms"] = _bar_ms(item)
                item["ended"] = True
            if eff_factor > 1:
                eng = _aggregate_factor_bars(eng, eff_factor, interval)
            bundle[sym] = eng
    return bundle


class CausalBarStore:
    """Immutable historical bar store enforcing strict <= cutoff_ms causal reads."""

    def __init__(self, bars_by_symbol: dict[str, list[dict[str, Any]]]):
        self._bars: dict[str, list[dict[str, Any]]] = {}
        self._ts: dict[str, list[int]] = {}
        for sym, series in bars_by_symbol.items():
            ordered = sorted(series, key=_bar_ms)
            self._bars[sym] = ordered
            self._ts[sym] = [_bar_ms(b) for b in ordered]

    @property
    def symbols(self) -> list[str]:
        return sorted(self._bars)

    def slice_through(self, symbol: str, cutoff_ms: int, *, max_bars: int | None = None) -> list[dict[str, Any]]:
        """Return ONLY bars with ts_ms <= cutoff_ms (zero look-ahead)."""
        ts_list = self._ts.get(symbol)
        if not ts_list:
            return []
        end_idx = bisect_right(ts_list, cutoff_ms)
        if end_idx <= 0:
            return []
        start_idx = max(0, end_idx - max_bars) if max_bars else 0
        return self._bars[symbol][start_idx:end_idx]

    def trading_days(self, symbols: list[str], start_date: date, end_date: date) -> list[date]:
        days: set[date] = set()
        for sym in symbols:
            for bar in self._bars.get(sym, ()):
                d = _bar_et_date(bar)
                if start_date <= d <= end_date:
                    days.add(d)
        return sorted(days)

    def spy_return_pct(self, start_date: date, end_date: date) -> float | None:
        spy = self._bars.get("SPY") or []
        in_range = [b for b in spy if start_date <= _bar_et_date(b) <= end_date]
        if not in_range:
            return None
        first_open = float(in_range[0]["open"])
        last_close = float(in_range[-1]["close"])
        return ((last_close / first_open) - 1.0) * 100.0 if first_open > 0 else None


def plan_windows(
    days: list[date],
    *,
    granularity: str,
    window_days: int = 5,
    max_runs: int = 30,
) -> list[tuple[date, date]]:
    """Build deterministic (start_date, end_date) run windows from available trading days."""
    if not days:
        return []
    max_runs = max(1, min(MAX_RUNS_PER_EXPERIMENT, int(max_runs)))
    if granularity == "single_day":
        if len(days) <= max_runs:
            return [(d, d) for d in days]
        # Evenly sample across the full range so regimes are well represented.
        step = (len(days) - 1) / max(1, max_runs - 1)
        picked = [days[round(i * step)] for i in range(max_runs)]
        return [(d, d) for d in dict.fromkeys(picked)]
    if granularity == "multi_day":
        span = max(2, int(window_days))
        if span >= len(days):
            return [(days[0], days[-1])]
        windows = []
        for idx in range(0, len(days) - span + 1, span):
            windows.append((days[idx], days[idx + span - 1]))
            if len(windows) >= max_runs:
                break
        return windows or [(days[0], days[-1])]
    # walk_forward: overlapping windows stepping by half a window
    span = max(3, int(window_days))
    step = max(1, span // 2)
    windows = []
    for idx in range(0, max(1, len(days) - span + 1), step):
        end_idx = min(len(days) - 1, idx + span - 1)
        windows.append((days[idx], days[end_idx]))
        if len(windows) >= max_runs:
            break
    return windows


# --------------------------------------------------------------------------- Causal synthetic options pricing

def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_option_price(spot: float, strike: float, t_years: float, vol: float, *, kind: str = "CALL", rate: float = 0.045) -> tuple[float, float, float]:
    """Causal Black-Scholes (price, delta, daily_theta) for modeled-chain historical options simulation."""
    if spot <= 0 or strike <= 0:
        return 0.01, 0.0, 0.0
    t = max(t_years, 1.0 / (252.0 * 390.0))
    sigma = max(0.08, min(2.5, vol))
    sqrt_t = math.sqrt(t)
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * t) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    disc = math.exp(-rate * t)
    pdf = math.exp(-0.5 * d1 * d1) / math.sqrt(2.0 * math.pi)
    if kind == "CALL":
        px = max(0.01, spot * _norm_cdf(d1) - strike * disc * _norm_cdf(d2))
        delta = _norm_cdf(d1)
        theta = (-(spot * pdf * sigma) / (2.0 * sqrt_t) - rate * strike * disc * _norm_cdf(d2)) / 365.0
    else:
        px = max(0.01, strike * disc * _norm_cdf(-d2) - spot * _norm_cdf(-d1))
        delta = _norm_cdf(d1) - 1.0
        theta = (-(spot * pdf * sigma) / (2.0 * sqrt_t) + rate * strike * disc * _norm_cdf(-d2)) / 365.0
    return round(px, 4), round(delta, 4), round(theta, 4)


def _realized_vol_causal(closes: list[float], window: int = 20, annual_bars: float = 252.0) -> float:
    if len(closes) < 6:
        return 0.28
    tail = closes[-(window + 1):]
    rets = [math.log(b / a) for a, b in zip(tail, tail[1:]) if a > 0 and b > 0]
    if len(rets) < 3:
        return 0.28
    mu = sum(rets) / len(rets)
    var = sum((r - mu) ** 2 for r in rets) / max(1, len(rets) - 1)
    return max(0.10, min(1.50, math.sqrt(var * annual_bars)))


# --------------------------------------------------------------------------- Core single-window causal simulator

def _apply_trim_preset(profile: exits.ExitProfile, preset: str | None) -> exits.ExitProfile:
    presets = getattr(exits, "TRIM_PRESETS", None)
    if not preset or not presets or preset not in presets:
        return profile
    patch = presets[preset]
    if not patch:
        return profile
    allowed = {k: v for k, v in patch.items() if k in exits.ExitProfile.__dataclass_fields__}
    return replace(profile, **allowed)


def _friction_per_share(profiles: dict[str, costs.CostProfile], symbol: str, price: float, cost_mult: float) -> float:
    if cost_mult <= 0 or price <= 0:
        return 0.0
    p = profiles.get(symbol)
    if p is None:
        return price * 0.0005 * cost_mult
    half = max(p.min_half_spread, price * p.half_spread_bps / 10_000.0)
    slip = price * p.slippage_bps / 10_000.0
    return (half + slip) * cost_mult


def _sell_fees(qty: float, price: float) -> float:
    return (qty * price * (_SEC_FEE / 1_000_000.0)) + min(qty * _TAF_PER_SHARE, _TAF_MAX)


def _compute_run_metrics(
    *,
    starting_equity: float,
    ending_equity: float,
    trades: list[dict[str, Any]],
    full_equities: list[float],
    session_equities: list[float],
    spy_return_pct: float | None,
    total_costs: float,
    ai_vetoes: int,
    ai_veto_outcomes: list[float],
    modeled_options: bool = False,
) -> dict[str, Any]:
    net_pnl = ending_equity - starting_equity
    return_pct = (net_pnl / starting_equity * 100.0) if starting_equity > 0 else 0.0
    alpha_pct = (return_pct - spy_return_pct) if spy_return_pct is not None else None

    # Aggregate fills by entry_id so staged trims never inflate trade count or win rate.
    entries: dict[str, dict[str, Any]] = {}
    for idx, t in enumerate(trades):
        eid = str(t.get("entry_id") or f"row-{idx}")
        ent = entries.setdefault(eid, {
            "symbol": t["symbol"], "playbook": t.get("playbook") or "default",
            "net_pnl": 0.0, "qty_total": 0.0, "r_weighted": 0.0, "mfe_r": 0.0, "mae_r": 0.0, "trims": 0,
        })
        qty = float(t.get("quantity") or 0.0)
        ent["net_pnl"] += float(t["realized_pnl"])
        ent["qty_total"] += qty
        ent["r_weighted"] += float(t.get("r_multiple") or 0.0) * max(qty, 1.0)
        ent["mfe_r"] = max(ent["mfe_r"], float(t.get("mfe_r") or 0.0))
        ent["mae_r"] = max(ent["mae_r"], float(t.get("mae_r") or 0.0))
        if t.get("is_trim"):
            ent["trims"] += 1

    entry_list = list(entries.values())
    pnls = [e["net_pnl"] for e in entry_list]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    win_rate = (len(wins) / len(pnls) * 100.0) if pnls else None
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    profit_factor = (gross_win / gross_loss) if gross_loss > 0 else (None if not gross_win else 99.0)
    rs = [e["r_weighted"] / max(e["qty_total"], 1.0) for e in entry_list]
    expectancy_r = (sum(rs) / len(rs)) if rs else None
    avg_mfe_r = (sum(e["mfe_r"] for e in entry_list) / len(entry_list)) if entry_list else None
    avg_mae_r = (sum(e["mae_r"] for e in entry_list) / len(entry_list)) if entry_list else None

    equities = full_equities or [starting_equity, ending_equity]
    _, dd_pct = max_drawdown([starting_equity, *equities])
    # Daily Sharpe/Sortino strictly from distinct session-end equity marks (>= 5 sessions).
    ratios = daily_ratio_metrics(session_equities, starting_equity) if len(session_equities) >= 5 else {"daily_sharpe": None, "daily_sortino": None}
    gross = net_pnl + total_costs
    cost_drag_pct = (total_costs / abs(gross) * 100.0) if abs(gross) > 1e-6 else None

    trimmed = [t for t in trades if t.get("is_trim")]
    full_exits = [t for t in trades if not t.get("is_trim")]
    trim_pnl = sum(float(t["realized_pnl"]) for t in trimmed)
    full_pnl = sum(float(t["realized_pnl"]) for t in full_exits)

    by_symbol: dict[str, dict[str, Any]] = {}
    by_playbook: dict[str, dict[str, Any]] = {}
    by_exit: Counter = Counter()
    for t in trades:
        by_exit[t["exit_reason"]] += 1
    for ent in entry_list:
        ent_r = ent["r_weighted"] / max(ent["qty_total"], 1.0)
        sym = ent["symbol"]
        s = by_symbol.setdefault(sym, {"symbol": sym, "trades": 0, "wins": 0, "trims": 0, "net_pnl": 0.0, "r_sum": 0.0})
        s["trades"] += 1
        s["wins"] += int(ent["net_pnl"] > 0)
        s["trims"] += ent["trims"]
        s["net_pnl"] += ent["net_pnl"]
        s["r_sum"] += ent_r

        pb = ent["playbook"]
        p = by_playbook.setdefault(pb, {"playbook": pb, "trades": 0, "wins": 0, "trims": 0, "net_pnl": 0.0, "r_sum": 0.0})
        p["trades"] += 1
        p["wins"] += int(ent["net_pnl"] > 0)
        p["trims"] += ent["trims"]
        p["net_pnl"] += ent["net_pnl"]
        p["r_sum"] += ent_r

    for bucket in (*by_symbol.values(), *by_playbook.values()):
        bucket["win_rate"] = round(bucket["wins"] / bucket["trades"] * 100.0, 2) if bucket["trades"] else 0.0
        bucket["expectancy_r"] = round(bucket["r_sum"] / bucket["trades"], 3) if bucket["trades"] else 0.0
        bucket["net_pnl"] = round(bucket["net_pnl"], 2)
        bucket.pop("r_sum", None)

    ai_veto_acc = None
    ai_lift = None
    if ai_veto_outcomes:
        avoided_losses = sum(1 for pnl in ai_veto_outcomes if pnl < 0)
        ai_veto_acc = round(avoided_losses / len(ai_veto_outcomes) * 100.0, 2)
        ai_lift = round(-sum(ai_veto_outcomes), 2)

    return {
        "starting_equity": round(starting_equity, 2),
        "ending_equity": round(ending_equity, 2),
        "net_pnl": round(net_pnl, 2),
        "return_pct": round(return_pct, 4),
        "spy_return_pct": round(spy_return_pct, 4) if spy_return_pct is not None else None,
        "alpha_pct": round(alpha_pct, 4) if alpha_pct is not None else None,
        "win_rate": round(win_rate, 2) if win_rate is not None else None,
        "profit_factor": round(profit_factor, 3) if profit_factor is not None else None,
        "expectancy_r": round(expectancy_r, 3) if expectancy_r is not None else None,
        "max_drawdown_pct": round(dd_pct, 3),
        "sharpe": round(ratios["daily_sharpe"], 3) if ratios.get("daily_sharpe") is not None else None,
        "sortino": round(ratios["daily_sortino"], 3) if ratios.get("daily_sortino") is not None else None,
        "cost_drag_pct": round(cost_drag_pct, 2) if cost_drag_pct is not None else None,
        "total_costs": round(total_costs, 2),
        "avg_mfe_r": round(avg_mfe_r, 3) if avg_mfe_r is not None else None,
        "avg_mae_r": round(avg_mae_r, 3) if avg_mae_r is not None else None,
        "total_trades": len(entry_list),
        "trimmed_trades": len(trimmed),
        "trim_realized_pnl": round(trim_pnl, 2),
        "full_exit_realized_pnl": round(full_pnl, 2),
        "ai_vetoes": ai_vetoes,
        "ai_veto_accuracy": ai_veto_acc,
        "ai_lift_pnl": ai_lift,
        "per_symbol": sorted(by_symbol.values(), key=lambda x: -x["net_pnl"]),
        "by_playbook": sorted(by_playbook.values(), key=lambda x: -x["net_pnl"]),
        "by_exit_reason": dict(by_exit),
        "modeled_options": modeled_options,
    }


def _simulate_counterfactual(
    store: CausalBarStore,
    symbol: str,
    entry_ms: int,
    end_ms: int,
    profile: exits.ExitProfile,
    qty: float,
    atr: float,
    cost_profiles: dict[str, costs.CostProfile],
    cost_mult: float,
    *,
    interval: str = "15m",
    modeled_options: bool = False,
    direction: int = 1,
    option_dte: int = 5,
    option_stop_pct: float = 0.35,
    trim_preset: str | None = None,
    equity_ref: float = 25_000.0,
    risk_pct: float = 0.02,
) -> float:
    """Counterfactual deterministic replay of an AI-vetoed trade (strictly for post-hoc AI lift scoring)."""
    all_bars = store.slice_through(symbol, end_ms)
    future = [b for b in all_bars if _bar_ms(b) >= entry_ms]
    if not future or atr <= 0:
        return 0.0
    entry_open = float(future[0]["open"])
    if entry_open <= 0:
        return 0.0

    if modeled_options:
        hist = store.slice_through(symbol, entry_ms - 1, max_bars=60)
        rv = _realized_vol_causal([float(b["close"]) for b in hist], annual_bars=252.0 if interval == "1d" else 252.0 * 26)
        kind = "CALL" if direction >= 0 else "PUT"
        strike = round(entry_open * (0.98 if kind == "CALL" else 1.02), 2)
        et_start = _bar_et_date(future[0])
        expiry_day = et_start + timedelta(days=max(1, option_dte))
        opt_mid, _, _ = bs_option_price(entry_open, strike, max(1, option_dte) / 365.0, rv, kind=kind)
        spread = max(0.02, opt_mid * 0.03) * cost_mult
        entry_px = opt_mid + spread * 0.5
        stop_dist = max(0.02, entry_px * option_stop_pct)
        opt_qty = int(max(0.0, equity_ref * risk_pct) // ((stop_dist + spread * 0.5) * 100.0))
        if opt_qty <= 0:
            return 0.0
        scale_out = _option_scale_out(option_stop_pct, trim_preset)
        opt_profile = exits.ExitProfile(
            horizon=profile.horizon, stop_atr=1.0,
            target_atr=None if scale_out else (0.50 / max(0.05, option_stop_pct)),
            trail_atr=0.55 if scale_out else None,
            breakeven_after_r=0.85 if scale_out else None,
            scale_out=scale_out, flatten="session_close" if interval != "1d" else "none",
        )
        state = exits.open_state(opt_profile, "long", entry_px, float(opt_qty), stop_dist)
        pnl = 0.0
        for b in future:
            dt = datetime.fromisoformat(b["timestamp"].replace("Z", "+00:00"))
            day = dt.astimezone(EASTERN).date()
            bounds = session_bounds(day)
            close_dt = _bar_close_dt(dt, interval, bounds)
            rem_days = max(0, (expiry_day - day).days)
            t_yr = max(0.001, rem_days / 365.0)
            o_p = bs_option_price(float(b["open"]), strike, t_yr, rv, kind=kind)[0]
            h_p = bs_option_price(float(b["high"]), strike, t_yr, rv, kind=kind)[0]
            l_p = bs_option_price(float(b["low"]), strike, t_yr, rv, kind=kind)[0]
            c_p = bs_option_price(float(b["close"]), strike, t_yr, rv, kind=kind)[0]
            ev_b = {"open": o_p, "high": max(o_p, h_p, l_p, c_p), "low": min(o_p, h_p, l_p, c_p), "close": c_p}
            close_at = (bounds[1] - timedelta(minutes=5)) if bounds and opt_profile.flatten == "session_close" else None
            actions, state = exits.step(opt_profile, state, ev_b, {"now": close_dt, "atr": stop_dist, "session_close": close_at})
            for act in actions:
                if act.kind in ("reduce", "exit") and act.quantity:
                    raw = float(act.price or ev_b["close"])
                    fill = max(0.01, raw - max(0.01, raw * 0.015) * cost_mult)
                    pnl += (fill - entry_px) * float(act.quantity) * 100.0
            if state.remaining_quantity <= 0:
                return pnl
        rem_days = max(0, (expiry_day - _bar_et_date(future[-1])).days)
        raw = bs_option_price(float(future[-1]["close"]), strike, max(0.001, rem_days / 365.0), rv, kind=kind)[0]
        fill = max(0.01, raw - max(0.01, raw * 0.015) * cost_mult)
        return pnl + (fill - entry_px) * state.remaining_quantity * 100.0

    if qty <= 0:
        return 0.0
    fric = _friction_per_share(cost_profiles, symbol, entry_open, cost_mult)
    entry_px = entry_open + fric
    try:
        state = exits.open_state(profile, "long", entry_px, qty, atr)
    except ValueError:
        return 0.0
    pnl = 0.0
    for b in future:
        dt = datetime.fromisoformat(b["timestamp"].replace("Z", "+00:00"))
        bounds = session_bounds(dt.astimezone(EASTERN).date())
        close_dt = _bar_close_dt(dt, interval, bounds)
        close_at = (bounds[1] - timedelta(minutes=5)) if bounds and profile.flatten == "session_close" else None
        actions, state = exits.step(profile, state, b, {"now": close_dt, "atr": atr, "session_close": close_at})
        for act in actions:
            if act.kind in ("reduce", "exit") and act.quantity:
                fill_px = max(0.01, float(act.price or b["close"]) - _friction_per_share(cost_profiles, symbol, float(act.price or b["close"]), cost_mult))
                pnl += (fill_px - entry_px) * float(act.quantity) - _sell_fees(float(act.quantity), fill_px)
        if state.remaining_quantity <= 0:
            return pnl
    last_close = float(future[-1]["close"])
    fill_px = max(0.01, last_close - _friction_per_share(cost_profiles, symbol, last_close, cost_mult))
    pnl += (fill_px - entry_px) * state.remaining_quantity - _sell_fees(state.remaining_quantity, fill_px)
    return pnl


def simulate_window(
    bars_by_symbol: dict[str, list[dict[str, Any]]],
    *,
    symbols: list[str],
    engine: str,
    interval: str,
    start_date: date,
    end_date: date,
    starting_equity: float = 25_000.0,
    config: dict[str, Any] | None = None,
    ai_advisor: CausalAIAdvisor | None = None,
    cancel_ev: threading.Event | None = None,
) -> dict[str, Any]:
    """Execute one strictly causal simulation window (1 market day or N market days) across ``symbols``."""
    cfg = dict(config or {})
    store = CausalBarStore(bars_by_symbol)
    active_symbols = [s for s in symbols if s in bars_by_symbol and bars_by_symbol[s]]
    if not active_symbols:
        raise SimLabError("No cached bars available for the selected symbols in this window.")

    cost_mode = str(cfg.get("cost_mode") or "default")
    cost_mult = float(cfg.get("cost_multiplier", 1.0))
    cost_profiles = costs.resolve_profiles(bars_by_symbol, cost_mode if cost_mode in costs.MODES else "default")
    trim_preset = cfg.get("trim_preset")
    risk_pct = float(cfg.get("risk_pct", 0.02))
    max_position_pct = float(cfg.get("max_position_pct", 0.25))
    max_positions = int(cfg.get("max_positions", 6))
    daily_loss_limit = float(cfg.get("daily_loss_limit", 0.08))
    strategy_name = str(cfg.get("strategy") or "ema")
    strategy_params = cfg.get("strategy_params") or {}
    horizon = "swing" if interval == "1d" else ("scalp" if interval in ("1m", "5m") else "intraday")
    modeled_options = engine == "options_sim"
    option_vertical = bool(cfg.get("allow_vertical_spreads", False))

    # Build strictly sorted global timeline of unique bar timestamps inside [start_date, end_date].
    timeline_bars: dict[int, dict[str, dict[str, Any]]] = defaultdict(dict)
    for sym in active_symbols:
        for bar in bars_by_symbol[sym]:
            d = _bar_et_date(bar)
            if start_date <= d <= end_date:
                timeline_bars[_bar_ms(bar)][sym] = bar
    timestamps = sorted(timeline_bars)
    if not timestamps:
        raise SimLabError(f"No bars inside {start_date}..{end_date} for {interval}.")

    end_ms = timestamps[-1]
    cash = float(starting_equity)
    positions: dict[str, dict[str, Any]] = {}
    pending_entries: dict[str, dict[str, Any]] = {}
    pending_exits: dict[str, str] = {}
    known_marks: dict[str, float] = {}  # prior completed bar closes only (strictly causal at open)
    trades: list[dict[str, Any]] = []
    curve: list[dict[str, Any]] = []
    full_equities: list[float] = []
    session_end_equity: dict[date, float] = {}
    total_costs = 0.0
    ai_vetoes = 0
    ai_veto_outcomes: list[float] = []
    session_start_equity: dict[date, float] = {}
    session_triage: dict[date, SimStrategyTriage] = {}
    ms_config = multi_sleeve.resolve_config(str(cfg.get("risk_level") or "balanced"), cfg.get("multi_sleeve_overrides")) if engine == "multi_sleeve" else None
    intraday_cfg = legacy_intraday.resolve_config(cfg.get("intraday_config")) if engine == "legacy_intraday" else None
    if intraday_cfg is not None:
        max_positions = int(cfg.get("max_positions", intraday_cfg.max_positions))
        daily_loss_limit = float(cfg.get("daily_loss_limit", intraday_cfg.daily_loss_limit))

    # Pre-resolve SPY first open for benchmark overlay.
    spy_in_window = {_bar_ms(b): float(b["close"]) for b in bars_by_symbol.get("SPY", ()) if start_date <= _bar_et_date(b) <= end_date}
    spy_base = next(iter(spy_in_window.values()), None)
    last_spy = spy_base

    def _open_phase_mark(sym_key: str, pos_obj: dict[str, Any], bmap: dict[str, dict[str, Any]], day_et: date) -> float:
        """Strictly causal open-time mark: uses ONLY bar_t.open or prior completed close, NEVER bar_t.close."""
        b = bmap.get(sym_key)
        spot_px = float(b["open"]) if b is not None else known_marks.get(sym_key)
        if spot_px is None or spot_px <= 0:
            return float(pos_obj["entry_price"])
        if pos_obj["instrument"].startswith("option"):
            rem_days = max(0, (pos_obj["expiry_day"] - day_et).days)
            t_yr = max(0.001, rem_days / 365.0)
            p1, _, _ = bs_option_price(spot_px, pos_obj["strike"], t_yr, pos_obj["rv"], kind=pos_obj["kind"])
            if pos_obj["cap_strike"] is not None:
                p2, _, _ = bs_option_price(spot_px, pos_obj["cap_strike"], t_yr, pos_obj["rv"], kind=pos_obj["kind"])
                return max(0.01, p1 - p2)
            return p1
        return spot_px

    for ts_ms in timestamps:
        if cancel_ev is not None and cancel_ev.is_set():
            break
        bar_map = timeline_bars[ts_ms]
        open_dt = datetime.fromtimestamp(ts_ms / 1000, UTC)
        et_day = open_dt.astimezone(EASTERN).date()
        bounds = session_bounds(et_day)
        close_dt = _bar_close_dt(open_dt, interval, bounds)
        if ts_ms in spy_in_window:
            last_spy = spy_in_window[ts_ms]

        # 0. Execute allocator-queued exits at THIS bar's open (strictly causal).
        for sym in list(pending_exits):
            if sym not in positions or sym not in bar_map:
                continue
            reason = pending_exits.pop(sym)
            pos = positions.pop(sym)
            bar = bar_map[sym]
            raw_px = float(bar["open"])
            fric = _friction_per_share(cost_profiles, sym, raw_px, cost_mult)
            qty_closed = float(pos["state"].remaining_quantity)
            fill_px = max(0.01, raw_px - fric)
            fee = _sell_fees(qty_closed, fill_px)
            mult = pos["multiplier"]
            realized = (fill_px - pos["entry_price"]) * qty_closed * mult - fee
            cash += qty_closed * fill_px * mult - fee
            total_costs += qty_closed * fric * mult + fee
            r_unit = max(1e-9, pos["state"].initial_risk_per_unit)
            trades.append({
                "entry_id": pos["entry_id"], "symbol": sym, "instrument": pos["instrument"], "playbook": pos["playbook"],
                "side": "long", "entry_time": pos["entry_time"], "exit_time": bar["timestamp"],
                "entry_price": round(pos["entry_price"], 4), "exit_price": round(fill_px, 4),
                "quantity": qty_closed, "is_trim": 0, "trim_level": 0,
                "realized_pnl": round(realized, 2),
                "r_multiple": round((fill_px - pos["entry_price"]) / r_unit, 3),
                "mfe_r": round(max(0.0, (pos["state"].high_water - pos["entry_price"]) / r_unit), 3),
                "mae_r": round(max(0.0, (pos["entry_price"] - pos["low_water"]) / r_unit), 3),
                "exit_reason": reason, "ai_verdict": pos.get("ai_verdict"), "ai_reason": pos.get("ai_reason"),
            })

        # 1. Fill pending entries queued from the previous completed bar at THIS bar's open (zero look-ahead).
        for sym in list(pending_entries):
            if sym not in bar_map:
                continue
            order = pending_entries.pop(sym)
            if sym in positions or len(positions) >= max_positions:
                continue
            bar = bar_map[sym]
            open_px = float(bar["open"])
            if open_px <= 0:
                continue

            if modeled_options:
                hist = store.slice_through(sym, ts_ms - 1, max_bars=60)
                rv = _realized_vol_causal([float(b["close"]) for b in hist], annual_bars=252.0 if interval == "1d" else 252.0 * 26)
                dte_days = int(cfg.get("option_dte", 30 if interval == "1d" else 5))
                t_yr = max(1, dte_days) / 365.0
                kind = "CALL" if order["direction"] >= 0 else "PUT"
                moneyness = 0.98 if kind == "CALL" else 1.02
                strike = round(open_px * moneyness, 2)
                opt_mid, delta, _ = bs_option_price(open_px, strike, t_yr, rv, kind=kind)
                if option_vertical and rv >= 0.32:
                    cap_strike = round(open_px * (1.06 if kind == "CALL" else 0.94), 2)
                    short_mid, _, _ = bs_option_price(open_px, cap_strike, t_yr, rv, kind=kind)
                    opt_mid = max(0.05, round(opt_mid - short_mid, 4))
                else:
                    cap_strike = None
                spread = max(0.02, opt_mid * 0.03) * cost_mult
                fill_px = opt_mid + spread * 0.5
                stop_pct = float(cfg.get("option_stop_pct", 0.35))
                stop_dist = max(0.02, fill_px * stop_pct)
                cur_eq_open = cash + sum(p["state"].remaining_quantity * _open_phase_mark(s, p, bar_map, et_day) * p["multiplier"] for s, p in positions.items())
                risk_dollars = max(0.0, cur_eq_open * order["risk_pct"])
                qty = int(risk_dollars // ((stop_dist + spread * 0.5) * 100.0))
                max_by_cash = int(cash // (fill_px * 100.0))
                max_by_pos = int((cur_eq_open * max_position_pct) // (fill_px * 100.0))
                qty = min(qty, max_by_cash, max_by_pos)
                if qty <= 0:
                    continue
                cash -= qty * fill_px * 100.0
                total_costs += qty * (spread * 0.5) * 100.0
                scale_out = _option_scale_out(stop_pct, trim_preset, trim_early=(order.get("ai_verdict") == "trim_early"))
                opt_profile = exits.ExitProfile(
                    horizon=horizon, stop_atr=1.0,
                    target_atr=None if scale_out else (0.50 / max(0.05, stop_pct)),
                    trail_atr=0.55 if scale_out else None,
                    breakeven_after_r=0.85 if scale_out else None,
                    scale_out=scale_out,
                    flatten="session_close" if interval != "1d" else "none",
                )
                state = exits.open_state(opt_profile, "long", fill_px, float(qty), stop_dist)
                positions[sym] = {
                    "entry_id": f"{sym}:{bar['timestamp']}",
                    "symbol": sym, "instrument": "option_spread" if cap_strike else "option",
                    "kind": kind, "strike": strike, "cap_strike": cap_strike, "expiry_day": et_day + timedelta(days=dte_days),
                    "rv": rv, "playbook": order["playbook"], "entry_time": bar["timestamp"],
                    "entry_price": fill_px, "multiplier": 100.0, "profile": opt_profile, "state": state,
                    "atr": stop_dist, "low_water": fill_px, "ai_verdict": order.get("ai_verdict"), "ai_reason": order.get("ai_reason"),
                }
                continue

            fric = _friction_per_share(cost_profiles, sym, open_px, cost_mult)
            fill_px = open_px + fric
            prof = order["profile"]
            atr_val = float(order["atr"])
            if atr_val <= 0:
                continue
            stop_dist = risk.atr_stop_distance(atr_val, prof.stop_atr)
            if stop_dist <= 0 or stop_dist >= fill_px:
                continue
            # Strictly causal open-time equity mark: NEVER reads bar_t.close!
            cur_eq = cash + sum(p["state"].remaining_quantity * _open_phase_mark(s, p, bar_map, et_day) * p["multiplier"] for s, p in positions.items())
            if order.get("target_weight"):
                qty = int((cur_eq * float(order["target_weight"])) // fill_px)
            else:
                qty = int((cur_eq * order["risk_pct"]) // (stop_dist + fric))
                qty = min(qty, int((cur_eq * order["max_position_pct"]) // fill_px))
            qty = min(qty, int(cash // fill_px))
            if qty <= 0:
                continue
            try:
                state = exits.open_state(prof, "long", fill_px, float(qty), atr_val)
            except ValueError:
                continue
            cash -= qty * fill_px
            total_costs += qty * fric
            positions[sym] = {
                "entry_id": f"{sym}:{bar['timestamp']}",
                "symbol": sym, "instrument": "stock", "playbook": order["playbook"],
                "entry_time": bar["timestamp"], "entry_price": fill_px, "multiplier": 1.0,
                "profile": prof, "state": state, "atr": atr_val, "low_water": fill_px,
                "ai_verdict": order.get("ai_verdict"), "ai_reason": order.get("ai_reason"),
            }

        # 2. Evaluate exits & staged winner trimming on every open position using THIS completed bar (available at close_dt).
        for sym in list(positions):
            if sym not in bar_map:
                continue
            pos = positions[sym]
            bar = bar_map[sym]
            if pos["instrument"].startswith("option"):
                rem_days = max(0, (pos["expiry_day"] - et_day).days)
                t_yr = max(0.001, rem_days / 365.0)
                kind = pos["kind"]
                def _opt_px(spot_v: float) -> float:
                    p1, _, _ = bs_option_price(spot_v, pos["strike"], t_yr, pos["rv"], kind=kind)
                    if pos["cap_strike"] is not None:
                        p2, _, _ = bs_option_price(spot_v, pos["cap_strike"], t_yr, pos["rv"], kind=kind)
                        return max(0.01, round(p1 - p2, 4))
                    return p1
                o_p, h_p, l_p, c_p = _opt_px(bar["open"]), _opt_px(bar["high"]), _opt_px(bar["low"]), _opt_px(bar["close"])
                eval_bar = {"open": o_p, "high": max(o_p, h_p, l_p, c_p), "low": min(o_p, h_p, l_p, c_p), "close": c_p}
            else:
                eval_bar = bar

            pos["low_water"] = min(pos["low_water"], float(eval_bar["low"]))
            close_at = (bounds[1] - timedelta(minutes=5)) if bounds and pos["profile"].flatten == "session_close" else None
            expiry_force = pos["instrument"].startswith("option") and (pos["expiry_day"] - et_day).days <= 1
            ctx = {"now": close_dt, "atr": pos["atr"], "session_close": close_at}
            if expiry_force:
                ctx["time_cutoff"] = close_dt
            actions, next_state = exits.step(pos["profile"], pos["state"], eval_bar, ctx)
            pos["state"] = next_state
            mult = pos["multiplier"]
            r_unit = max(1e-9, pos["state"].initial_risk_per_unit)
            mfe_r = (pos["state"].high_water - pos["entry_price"]) / r_unit
            mae_r = (pos["entry_price"] - pos["low_water"]) / r_unit
            for act in actions:
                if act.kind in ("reduce", "exit") and act.quantity and act.quantity > 0:
                    raw_px = float(act.price if act.price is not None else eval_bar["close"])
                    if pos["instrument"].startswith("option"):
                        fric = max(0.01, raw_px * 0.015) * cost_mult
                        fee = 0.0
                    else:
                        fric = _friction_per_share(cost_profiles, sym, raw_px, cost_mult)
                        fee = _sell_fees(float(act.quantity), max(0.01, raw_px - fric))
                    fill_px = max(0.01, raw_px - fric)
                    qty_closed = float(act.quantity)
                    proceeds = qty_closed * fill_px * mult - fee
                    realized = (fill_px - pos["entry_price"]) * qty_closed * mult - fee
                    cash += proceeds
                    total_costs += qty_closed * fric * mult + fee
                    trades.append({
                        "entry_id": pos["entry_id"], "symbol": sym, "instrument": pos["instrument"], "playbook": pos["playbook"],
                        "side": "long", "entry_time": pos["entry_time"], "exit_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "entry_price": round(pos["entry_price"], 4), "exit_price": round(fill_px, 4),
                        "quantity": qty_closed, "is_trim": 1 if act.kind == "reduce" else 0,
                        "trim_level": int(pos["state"].scaled_levels_done) if act.kind == "reduce" else 0,
                        "realized_pnl": round(realized, 2),
                        "r_multiple": round((fill_px - pos["entry_price"]) / r_unit, 3),
                        "mfe_r": round(max(0.0, mfe_r), 3), "mae_r": round(max(0.0, mae_r), 3),
                        "exit_reason": act.reason or ("scale_out" if act.kind == "reduce" else "exit"),
                        "ai_verdict": pos.get("ai_verdict"), "ai_reason": pos.get("ai_reason"),
                    })
            if pos["state"].remaining_quantity <= 0:
                positions.pop(sym, None)

        # Update completed-bar known marks now that bar_t has finished.
        for s_sym, s_bar in bar_map.items():
            known_marks[s_sym] = float(s_bar["close"])

        # 3. Mark portfolio equity at this bar's close (known at close_dt).
        pos_val = 0.0
        for sym, pos in positions.items():
            mark_bar = bar_map.get(sym)
            if mark_bar is None:
                hist = store.slice_through(sym, ts_ms, max_bars=1)
                mark_bar = hist[-1] if hist else None
            if mark_bar is None:
                mark_px = pos["entry_price"]
            elif pos["instrument"].startswith("option"):
                rem_days = max(0, (pos["expiry_day"] - et_day).days)
                p1, _, _ = bs_option_price(float(mark_bar["close"]), pos["strike"], max(0.001, rem_days / 365.0), pos["rv"], kind=pos["kind"])
                if pos["cap_strike"] is not None:
                    p2, _, _ = bs_option_price(float(mark_bar["close"]), pos["cap_strike"], max(0.001, rem_days / 365.0), pos["rv"], kind=pos["kind"])
                    mark_px = max(0.01, p1 - p2)
                else:
                    mark_px = p1
            else:
                mark_px = float(mark_bar["close"])
            pos_val += pos["state"].remaining_quantity * mark_px * pos["multiplier"]
        equity = cash + pos_val
        full_equities.append(equity)
        session_start_equity.setdefault(et_day, equity)
        session_end_equity[et_day] = equity
        spy_eq = (starting_equity * (last_spy / spy_base)) if (spy_base and last_spy) else None
        curve.append({"t": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), "equity": round(equity, 2),
                      "spy_equity": round(spy_eq, 2) if spy_eq is not None else None})

        # Daily loss circuit breaker check (never blocks exits, only new entries).
        day_start = session_start_equity[et_day]
        if day_start > 0 and (equity - day_start) / day_start <= -daily_loss_limit:
            continue

        # Optional per-session AI triage (once per trading day, strictly causal at close_dt).
        triage = session_triage.get(et_day)
        if ai_advisor is not None and triage is None:
            spy_hist = store.slice_through("SPY", ts_ms, max_bars=30)
            spy_ret = ((spy_hist[-1]["close"] / spy_hist[0]["close"]) - 1.0) * 100.0 if len(spy_hist) >= 2 and spy_hist[0]["close"] > 0 else 0.0
            triage, _ = ai_advisor.triage_session(as_of=close_dt, snapshot={
                "benchmark_recent_return_pct": round(spy_ret, 3),
                "open_positions": len(positions),
                "equity_vs_start_pct": round((equity / starting_equity - 1.0) * 100.0, 2),
            })
            session_triage[et_day] = triage

        # 4. Generate strictly causal signals for NEXT bar open.
        if ts_ms == end_ms:
            continue

        if engine == "multi_sleeve" and interval == "1d":
            bars_slice = {s: store.slice_through(s, ts_ms, max_bars=280) for s in active_symbols}
            if "SPY" in bars_by_symbol:
                bars_slice["SPY"] = store.slice_through("SPY", ts_ms, max_bars=280)
            open_pos_map = {
                s: {
                    "quantity": int(p["state"].remaining_quantity),
                    "shares": int(p["state"].remaining_quantity),
                    "entry_price": float(p["entry_price"]),
                    "stop_price": float(p["state"].stop),
                    "initial_risk": p["state"].initial_risk_per_unit,
                    "atr": p["atr"],
                    "opened_at": p["entry_time"],
                    "sleeve": p["playbook"],
                }
                for s, p in positions.items()
            }
            try:
                plan = multi_sleeve.evaluate_portfolio(
                    close_dt, bars_slice, equity=equity, cash=cash,
                    open_positions=open_pos_map, working_buy_risk=0.0, config=ms_config,
                    event_statuses={}, adverse_news={},
                )
            except Exception:
                continue
            for ex_item in plan.get("exits", ()):
                ex_sym = ex_item.get("symbol")
                if ex_sym and ex_sym in positions:
                    pending_exits[ex_sym] = str(ex_item.get("reason") or "allocator_exit")
            if len(positions) >= max_positions:
                continue
            for item in plan.get("entries", ()):
                sym = item.get("symbol")
                if not sym or sym in positions or sym in pending_entries:
                    continue
                sleeve = item.get("sleeve") or "momentum"
                prof = _apply_trim_preset(multi_sleeve.sleeve_profile(sleeve, ms_config), trim_preset)
                hist = bars_slice.get(sym) or []
                atrs = atr_series(hist, 14) if len(hist) >= 15 else []
                atr_v = next((a for a in reversed(atrs) if a is not None and a > 0), 0.0)
                if atr_v <= 0:
                    continue
                verdict_label, verdict_reason = None, None
                if ai_advisor is not None:
                    v, _ = ai_advisor.review_entry(
                        as_of=close_dt, symbol=sym, playbook=sleeve, side="long",
                        signal_strength=float(item.get("score") or 0.7),
                        features={"atr_pct": round(atr_v / max(1e-6, hist[-1]["close"]) * 100, 2),
                                  "target_weight": item.get("target_weight")},
                        triage=triage,
                    )
                    verdict_label, verdict_reason = v.decision, v.rationale
                    if v.decision == "veto":
                        ai_vetoes += 1
                        qty_est = int((equity * float(item.get("target_weight") or 0.1)) // max(0.01, hist[-1]["close"]))
                        ai_veto_outcomes.append(_simulate_counterfactual(
                            store, sym, ts_ms + 1, end_ms, prof, qty_est, atr_v, cost_profiles, cost_mult, interval=interval,
                        ))
                        continue
                    if v.decision == "trim_early":
                        prof = _apply_trim_preset(prof, "conservative_lock")
                pending_entries[sym] = {
                    "direction": 1, "playbook": sleeve, "profile": prof, "atr": atr_v,
                    "risk_pct": risk_pct, "max_position_pct": max_position_pct,
                    "target_weight": item.get("target_weight"), "ai_verdict": verdict_label, "ai_reason": verdict_reason,
                }
            continue

        if len(positions) >= max_positions:
            continue

        # Bar-by-bar per-symbol engines: legacy_intraday, single_strategy, auto_select, options_sim.
        for sym in active_symbols:
            if sym in positions or sym in pending_entries or sym not in bar_map:
                continue
            hist = store.slice_through(sym, ts_ms, max_bars=WARMUP_BARS.get(interval, 220))
            if len(hist) < 25:
                continue
            atrs = atr_series(hist, 14)
            atr_v = next((a for a in reversed(atrs) if a is not None and a > 0), 0.0)
            if atr_v <= 0:
                continue
            candle_ts = close_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            direction, strength, playbook, prof = 0, 0.0, strategy_name, exits.paper_default_profile(horizon)
            eff_risk, eff_max_pos = risk_pct, max_position_pct

            if engine == "legacy_intraday":
                ev = legacy_intraday.evaluate_ensemble(hist, str(hist[-1]["timestamp"]), cfg.get("intraday_config"), horizon=horizon, interval=interval)
                direction = int(ev.get("signal") or 0)
                if direction <= 0:  # Paper stocks are long-only
                    continue
                strength = abs(float(ev.get("score") or 0.7))
                playbook = str(ev.get("primary_strategy") or "legacy_intraday")
                prof = exits.ExitProfile.from_dict(ev["exit_profile"]) if ev.get("exit_profile") else exits.paper_default_profile(horizon)
                eff_risk = float(ev.get("risk_pct") or risk_pct)
                eff_max_pos = float(ev.get("max_position_pct") or max_position_pct)
            elif engine in ("single_strategy", "options_sim"):
                try:
                    resolved = signal_core.resolve_strategy(strategy_name)
                    spec = signal_core.spec_for(resolved, strategy_params) if signal_core.is_combined(resolved) else signal_core.strategy_spec(resolved)
                    if resolved in signal_core.MODE_STRATEGIES and resolved != "ai":
                        spec = signal_core.spec_for(resolved, strategy_params)
                    ev = signal_core.indicators.evaluate_strategy(spec, hist)
                    direction = int(ev.get("signal") or 0)
                    strength = float(ev.get("strength") or 0.6)
                    playbook = resolved
                except Exception:
                    continue
                if direction == 0 or (not modeled_options and direction < 0):
                    continue
            else:  # auto_select: diversified vote across top complementary strategies
                candidates = cfg.get("auto_strategies") or ["ema", "rsi_reversion", "macd", "adx", "vwap"]
                votes = []
                for cand in candidates:
                    try:
                        res = signal_core.resolve_strategy(cand)
                        spec = signal_core.spec_for(res, {}) if (signal_core.is_combined(res) or res in signal_core.MODE_STRATEGIES) else res
                        ev = signal_core.indicators.evaluate_strategy(spec, hist)
                        if int(ev.get("signal") or 0) > 0:
                            votes.append((float(ev.get("strength") or 0.6), res))
                    except Exception:
                        continue
                if not votes:
                    continue
                votes.sort(key=lambda item: -item[0])
                direction, strength, playbook = 1, votes[0][0], votes[0][1]

            prof = _apply_trim_preset(prof, trim_preset)
            verdict_label, verdict_reason = None, None
            if ai_advisor is not None:
                recent_ret = ((hist[-1]["close"] / hist[-6]["close"]) - 1.0) * 100.0 if len(hist) >= 6 and hist[-6]["close"] > 0 else 0.0
                v, _ = ai_advisor.review_entry(
                    as_of=close_dt, symbol=sym, playbook=playbook, side="long" if direction > 0 else "short",
                    signal_strength=strength,
                    features={
                        "atr_pct": round(atr_v / max(1e-6, hist[-1]["close"]) * 100.0, 2),
                        "recent_5bar_return_pct": round(recent_ret, 2),
                        "bar_range_vs_atr": round((hist[-1]["high"] - hist[-1]["low"]) / atr_v, 2),
                        "open_positions": len(positions),
                    },
                    triage=triage,
                )
                verdict_label, verdict_reason = v.decision, v.rationale
                if v.decision == "veto":
                    ai_vetoes += 1
                    stop_d = risk.atr_stop_distance(atr_v, prof.stop_atr)
                    qty_est = int((equity * eff_risk) // max(0.01, stop_d)) if stop_d > 0 else 0
                    ai_veto_outcomes.append(_simulate_counterfactual(
                        store, sym, ts_ms + 1, end_ms, prof, qty_est, atr_v, cost_profiles, cost_mult,
                        interval=interval, modeled_options=modeled_options, direction=direction,
                        option_dte=int(cfg.get("option_dte", 30 if interval == "1d" else 5)),
                        option_stop_pct=float(cfg.get("option_stop_pct", 0.35)),
                        trim_preset=trim_preset, equity_ref=equity, risk_pct=eff_risk,
                    ))
                    continue
                if v.decision == "trim_early":
                    prof = _apply_trim_preset(prof, "conservative_lock")

            pending_entries[sym] = {
                "direction": direction, "playbook": playbook, "profile": prof, "atr": atr_v,
                "risk_pct": eff_risk, "max_position_pct": eff_max_pos,
                "ai_verdict": verdict_label, "ai_reason": verdict_reason,
            }

    # Close any open positions cleanly at final window close for fair single-window P&L accounting.
    final_bars = timeline_bars[end_ms]
    for sym in list(positions):
        pos = positions.pop(sym)
        bar = final_bars.get(sym) or store.slice_through(sym, end_ms, max_bars=1)[-1]
        if pos["instrument"].startswith("option"):
            rem_days = max(0, (pos["expiry_day"] - _bar_et_date(bar)).days)
            p1, _, _ = bs_option_price(float(bar["close"]), pos["strike"], max(0.001, rem_days / 365.0), pos["rv"], kind=pos["kind"])
            raw_px = max(0.01, p1 - bs_option_price(float(bar["close"]), pos["cap_strike"], max(0.001, rem_days / 365.0), pos["rv"], kind=pos["kind"])[0]) if pos["cap_strike"] else p1
            fric = max(0.01, raw_px * 0.015) * cost_mult
            fee = 0.0
        else:
            raw_px = float(bar["close"])
            fric = _friction_per_share(cost_profiles, sym, raw_px, cost_mult)
            fee = _sell_fees(pos["state"].remaining_quantity, max(0.01, raw_px - fric))
        fill_px = max(0.01, raw_px - fric)
        qty_closed = pos["state"].remaining_quantity
        mult = pos["multiplier"]
        realized = (fill_px - pos["entry_price"]) * qty_closed * mult - fee
        cash += qty_closed * fill_px * mult - fee
        total_costs += qty_closed * fric * mult + fee
        r_unit = max(1e-9, pos["state"].initial_risk_per_unit)
        trades.append({
            "entry_id": pos["entry_id"], "symbol": sym, "instrument": pos["instrument"], "playbook": pos["playbook"],
            "side": "long", "entry_time": pos["entry_time"], "exit_time": bar["timestamp"],
            "entry_price": round(pos["entry_price"], 4), "exit_price": round(fill_px, 4),
            "quantity": qty_closed, "is_trim": 0, "trim_level": 0,
            "realized_pnl": round(realized, 2),
            "r_multiple": round((fill_px - pos["entry_price"]) / r_unit, 3),
            "mfe_r": round(max(0.0, (pos["state"].high_water - pos["entry_price"]) / r_unit), 3),
            "mae_r": round(max(0.0, (pos["entry_price"] - pos["low_water"]) / r_unit), 3),
            "exit_reason": "window_end", "ai_verdict": pos.get("ai_verdict"), "ai_reason": pos.get("ai_reason"),
        })

    if curve:
        curve[-1]["equity"] = round(cash, 2)
    if full_equities:
        full_equities[-1] = cash
    if session_end_equity:
        last_day = max(session_end_equity)
        session_end_equity[last_day] = cash
    session_equities = [session_end_equity[d] for d in sorted(session_end_equity)]

    # Compute drawdown on full-resolution marks BEFORE downsampling the stored chart curve.
    metrics = _compute_run_metrics(
        starting_equity=starting_equity, ending_equity=cash, trades=trades,
        full_equities=full_equities, session_equities=session_equities,
        spy_return_pct=store.spy_return_pct(start_date, end_date), total_costs=total_costs,
        ai_vetoes=ai_vetoes, ai_veto_outcomes=ai_veto_outcomes, modeled_options=modeled_options,
    )
    if len(curve) > 400:
        step = (len(curve) - 1) / 399.0
        curve = [curve[round(i * step)] for i in range(400)]
    return {
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "symbols": active_symbols,
        "metrics": metrics,
        "curve": curve,
        "trades": trades,
    }


def _worker_run(job: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Top-level picklable worker function for spawn ProcessPoolExecutor (no SQLite handles inside workers)."""
    result = simulate_window(
        job["bars"],
        symbols=job["symbols"],
        engine=job["engine"],
        interval=job["interval"],
        start_date=date.fromisoformat(job["start_date"]),
        end_date=date.fromisoformat(job["end_date"]),
        starting_equity=job["starting_equity"],
        config=job["config"],
        ai_advisor=None,
    )
    return job["meta"], result


# --------------------------------------------------------------------------- Experiment persistence & async execution

def _save_run(db_path: Path, experiment_id: str, meta: dict[str, Any], result: dict[str, Any]) -> str:
    run_id = uuid4().hex
    m = result["metrics"]
    with transaction(db_path) as conn:
        conn.execute(
            """INSERT INTO sim_runs (
                id, experiment_id, variant, ai_enabled, start_date, end_date, symbols_json,
                starting_equity, ending_equity, net_pnl, return_pct, spy_return_pct, alpha_pct,
                win_rate, profit_factor, expectancy_r, max_drawdown_pct, sharpe, sortino,
                cost_drag_pct, avg_mfe_r, avg_mae_r, total_trades, trimmed_trades,
                ai_vetoes, ai_veto_accuracy, metrics_json, curve_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                run_id, experiment_id, meta["variant"], int(bool(meta["ai_enabled"])),
                result["start_date"], result["end_date"], json.dumps(result["symbols"]),
                m["starting_equity"], m["ending_equity"], m["net_pnl"], m["return_pct"],
                m["spy_return_pct"], m["alpha_pct"], m["win_rate"], m["profit_factor"],
                m["expectancy_r"], m["max_drawdown_pct"], m["sharpe"], m["sortino"],
                m["cost_drag_pct"], m["avg_mfe_r"], m["avg_mae_r"], m["total_trades"],
                m["trimmed_trades"], m["ai_vetoes"], m["ai_veto_accuracy"],
                json.dumps(m, separators=(",", ":")), json.dumps(result["curve"], separators=(",", ":")),
            ),
        )
        for tr in result["trades"]:
            conn.execute(
                """INSERT INTO sim_trades (
                    run_id, symbol, instrument, playbook, side, entry_time, exit_time,
                    entry_price, exit_price, quantity, is_trim, trim_level, realized_pnl,
                    r_multiple, mfe_r, mae_r, exit_reason, ai_verdict, ai_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id, tr["symbol"], tr["instrument"], tr["playbook"], tr["side"],
                    tr["entry_time"], tr["exit_time"], tr["entry_price"], tr["exit_price"],
                    tr["quantity"], tr["is_trim"], tr["trim_level"], tr["realized_pnl"],
                    tr["r_multiple"], tr["mfe_r"], tr["mae_r"], tr["exit_reason"],
                    tr.get("ai_verdict"), tr.get("ai_reason"),
                ),
            )
        conn.execute(
            "UPDATE sim_experiments SET progress_done = progress_done + 1 WHERE id = ?",
            (experiment_id,),
        )
    return run_id


def _summarize_experiment(runs: list[dict[str, Any]]) -> dict[str, Any]:
    by_variant: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in runs:
        by_variant[r["variant"]].append(r)
    summary_variants = {}
    for var, items in by_variant.items():
        rets = [float(x["return_pct"]) for x in items]
        pnls = [float(x["net_pnl"]) for x in items]
        alphas = [float(x["alpha_pct"]) for x in items if x["alpha_pct"] is not None]
        pfs = [float(x["profit_factor"]) for x in items if x["profit_factor"] is not None and x["profit_factor"] < 90]
        dds = [float(x["max_drawdown_pct"]) for x in items if x["max_drawdown_pct"] is not None]
        pos_days = sum(1 for p in pnls if p > 0)
        summary_variants[var] = {
            "runs": len(items),
            "positive_runs": pos_days,
            "positive_run_pct": round(pos_days / len(items) * 100.0, 2) if items else 0.0,
            "total_net_pnl": round(sum(pnls), 2),
            "avg_return_pct": round(sum(rets) / len(rets), 4) if rets else 0.0,
            "avg_alpha_pct": round(sum(alphas) / len(alphas), 4) if alphas else None,
            "avg_profit_factor": round(sum(pfs) / len(pfs), 3) if pfs else None,
            "worst_drawdown_pct": round(max(dds), 3) if dds else 0.0,
            "total_trades": sum(int(x["total_trades"]) for x in items),
            "trimmed_trades": sum(int(x["trimmed_trades"]) for x in items),
            "ai_vetoes": sum(int(x["ai_vetoes"]) for x in items),
        }
    return {"variants": summary_variants, "total_runs": len(runs)}


def _execute_experiment(
    db_path: Path,
    experiment_id: str,
    spec: dict[str, Any],
    cancel_ev: threading.Event,
    mock_ai_fn=None,
) -> None:
    try:
        with transaction(db_path) as conn:
            conn.execute("UPDATE sim_experiments SET status = 'running' WHERE id = ?", (experiment_id,))
        symbols = list(spec["symbols"])
        interval = spec["interval"]
        start_d = date.fromisoformat(spec["start_date"])
        end_d = date.fromisoformat(spec["end_date"])
        bars = load_bars_bundle(db_path, symbols, interval, start_d, end_d)
        store = CausalBarStore(bars)
        days = store.trading_days(symbols, start_d, end_d)
        windows = plan_windows(days, granularity=spec["granularity"], window_days=spec["window_days"], max_runs=spec["max_runs"])
        if not windows:
            raise SimLabError("No cached trading sessions found in that date range and interval.")

        variants: list[tuple[str, bool, dict[str, Any]]] = []
        base_cfg = dict(spec.get("config") or {})
        compare_cfg = spec.get("compare_config")
        ai_mode = spec["ai_mode"]
        if ai_mode == "paired_ab":
            variants.append(("non_ai", False, base_cfg))
            variants.append(("ai", True, base_cfg))
        elif compare_cfg:
            variants.append(("variant_a", ai_mode == "ai", base_cfg))
            variants.append(("variant_b", ai_mode == "ai", {**base_cfg, **compare_cfg}))
        else:
            variants.append(("ai" if ai_mode == "ai" else "baseline", ai_mode == "ai", base_cfg))

        total_jobs = len(windows) * len(variants)
        with transaction(db_path) as conn:
            conn.execute("UPDATE sim_experiments SET progress_total = ? WHERE id = ?", (total_jobs, experiment_id))

        non_ai_jobs = []
        ai_jobs = []
        for w_start, w_end in windows:
            for var_name, use_ai, v_cfg in variants:
                entry = {
                    "meta": {"variant": var_name, "ai_enabled": use_ai},
                    "bars": bars, "symbols": symbols, "engine": spec["engine"], "interval": interval,
                    "start_date": w_start.isoformat(), "end_date": w_end.isoformat(),
                    "starting_equity": float(spec["starting_equity"]), "config": v_cfg,
                }
                if use_ai:
                    ai_jobs.append(entry)
                else:
                    non_ai_jobs.append(entry)

        workers = max(1, min(MAX_WORKERS, int(spec.get("workers") or DEFAULT_WORKERS)))
        # Run Non-AI jobs in parallel across CPU cores using safe spawn context.
        if non_ai_jobs:
            if workers > 1 and len(non_ai_jobs) > 1:
                ctx = multiprocessing.get_context("spawn")
                with ProcessPoolExecutor(max_workers=min(workers, len(non_ai_jobs)), mp_context=ctx) as pool:
                    futures = [pool.submit(_worker_run, job) for job in non_ai_jobs]
                    for fut in as_completed(futures):
                        if cancel_ev.is_set():
                            for pending in futures:
                                pending.cancel()
                            break
                        meta, result = fut.result()
                        _save_run(db_path, experiment_id, meta, result)
            else:
                for job in non_ai_jobs:
                    if cancel_ev.is_set():
                        break
                    meta, result = _worker_run(job)
                    _save_run(db_path, experiment_id, meta, result)

        # Run AI-assisted jobs sequentially in-process so ai_router spend accounting & sim_ai_cache stay clean.
        ai_spent = 0.0
        if ai_jobs and not cancel_ev.is_set():
            advisor = CausalAIAdvisor(
                db_path=db_path, symbols=symbols, blind_dates=bool(spec.get("blind_dates", True)),
                budget_usd=float(spec.get("ai_budget_usd", 1.0)), mock_fn=mock_ai_fn, cancel_ev=cancel_ev,
            )
            for job in ai_jobs:
                if cancel_ev.is_set():
                    break
                result = simulate_window(
                    job["bars"], symbols=job["symbols"], engine=job["engine"], interval=job["interval"],
                    start_date=date.fromisoformat(job["start_date"]), end_date=date.fromisoformat(job["end_date"]),
                    starting_equity=job["starting_equity"], config=job["config"], ai_advisor=advisor, cancel_ev=cancel_ev,
                )
                if not cancel_ev.is_set():
                    _save_run(db_path, experiment_id, job["meta"], result)
            ai_spent = advisor.stats.spent_usd

        with _reader(db_path) as conn:
            saved_runs = [dict(r) for r in conn.execute("SELECT * FROM sim_runs WHERE experiment_id = ?", (experiment_id,))]
        summary = _summarize_experiment(saved_runs)
        final_status = "cancelled" if cancel_ev.is_set() else "completed"
        with transaction(db_path) as conn:
            conn.execute(
                """UPDATE sim_experiments
                   SET status = ?, ai_spent_usd = ?, summary_json = ?, finished_at = ?
                   WHERE id = ?""",
                (final_status, round(ai_spent, 6), json.dumps(summary, separators=(",", ":")), stamp(datetime.now(UTC)), experiment_id),
            )
    except Exception as exc:
        log.exception("Causal lab experiment %s failed", experiment_id)
        with transaction(db_path) as conn:
            conn.execute(
                "UPDATE sim_experiments SET status = 'failed', error = ?, finished_at = ? WHERE id = ?",
                (str(exc)[:500], stamp(datetime.now(UTC)), experiment_id),
            )
    finally:
        with _active_lock:
            _cancel_events.pop(experiment_id, None)
            _active_threads.pop(experiment_id, None)


def start_experiment(
    db_path: Path,
    *,
    profile_id: str,
    name: str,
    engine: str,
    granularity: str,
    interval: str,
    symbols: list[str],
    start_date: str,
    end_date: str,
    window_days: int = 5,
    max_runs: int = 20,
    starting_equity: float = 25_000.0,
    ai_mode: str = "none",
    blind_dates: bool = True,
    ai_budget_usd: float = 1.0,
    workers: int = DEFAULT_WORKERS,
    config: dict[str, Any] | None = None,
    compare_config: dict[str, Any] | None = None,
    synchronous: bool = False,
    mock_ai_fn=None,
) -> dict[str, Any]:
    if engine not in SUPPORTED_ENGINES:
        raise SimLabError(f"Unsupported engine '{engine}'.")
    if granularity not in SUPPORTED_GRANULARITIES:
        raise SimLabError(f"Unsupported granularity '{granularity}'.")
    if interval not in SUPPORTED_INTERVALS:
        raise SimLabError(f"Unsupported interval '{interval}'.")
    if ai_mode not in SUPPORTED_AI_MODES:
        raise SimLabError(f"Unsupported ai_mode '{ai_mode}'.")
    clean_symbols = list(dict.fromkeys(str(s).strip().upper() for s in symbols if str(s).strip()))[:MAX_SYMBOLS_PER_EXPERIMENT]
    if not clean_symbols:
        raise SimLabError("Select at least one symbol.")
    s_date, e_date = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if s_date > e_date:
        raise SimLabError("start_date must be on or before end_date.")
    eff_workers = max(1, min(MAX_WORKERS, int(workers)))
    exp_id = "sim_" + uuid4().hex
    spec = {
        "engine": engine, "granularity": granularity, "interval": interval, "symbols": clean_symbols,
        "start_date": s_date.isoformat(), "end_date": e_date.isoformat(), "window_days": max(1, int(window_days)),
        "max_runs": max(1, min(MAX_RUNS_PER_EXPERIMENT, int(max_runs))),
        "starting_equity": float(starting_equity), "ai_mode": ai_mode, "blind_dates": bool(blind_dates),
        "ai_budget_usd": max(0.0, min(25.0, float(ai_budget_usd))), "workers": eff_workers,
        "config": dict(config or {}), "compare_config": dict(compare_config) if compare_config else None,
    }
    created = stamp(datetime.now(UTC))
    with transaction(db_path) as conn:
        conn.execute(
            """INSERT INTO sim_experiments (
                id, profile_id, name, mode, granularity, interval, ai_mode, blind_dates,
                ai_budget_usd, ai_spent_usd, workers, config_json, status, progress_done, progress_total, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?, 'queued', 0, 0, ?)""",
            (
                exp_id, str(profile_id), name.strip()[:120] or f"{engine} {interval}",
                engine, granularity, interval, ai_mode, int(bool(blind_dates)),
                spec["ai_budget_usd"], eff_workers, json.dumps(spec, separators=(",", ":")), created,
            ),
        )

    if not synchronous:
        with _active_lock:
            running = sum(1 for th in _active_threads.values() if th.is_alive())
            if running >= MAX_ACTIVE_EXPERIMENTS:
                raise SimLabError(f"At most {MAX_ACTIVE_EXPERIMENTS} background Lab experiments can run concurrently. Wait or cancel one first.")

    cancel_ev = threading.Event()
    if synchronous:
        _execute_experiment(Path(db_path), exp_id, spec, cancel_ev, mock_ai_fn=mock_ai_fn)
        return get_experiment(db_path, exp_id)

    thread = threading.Thread(
        target=_execute_experiment,
        args=(Path(db_path), exp_id, spec, cancel_ev, mock_ai_fn),
        name=f"sim-lab-{exp_id[:10]}",
        daemon=True,
    )
    with _active_lock:
        _cancel_events[exp_id] = cancel_ev
        _active_threads[exp_id] = thread
    thread.start()
    return get_experiment(db_path, exp_id)


def cancel_experiment(db_path: Path, experiment_id: str) -> dict[str, Any]:
    with _active_lock:
        ev = _cancel_events.get(experiment_id)
        if ev is not None:
            ev.set()
    with transaction(db_path) as conn:
        conn.execute(
            "UPDATE sim_experiments SET status = 'cancelled', finished_at = COALESCE(finished_at, ?) WHERE id = ? AND status IN ('queued', 'running')",
            (stamp(datetime.now(UTC)), experiment_id),
        )
    return get_experiment(db_path, experiment_id)


def delete_experiment(db_path: Path, experiment_id: str) -> bool:
    cancel_experiment(db_path, experiment_id)
    with transaction(db_path) as conn:
        cur = conn.execute("DELETE FROM sim_experiments WHERE id = ?", (experiment_id,))
    return cur.rowcount > 0


def list_experiments(db_path: Path, profile_id: str, *, limit: int = 40) -> list[dict[str, Any]]:
    with _reader(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM sim_experiments WHERE profile_id = ? ORDER BY created_at DESC LIMIT ?",
            (str(profile_id), max(1, min(100, int(limit)))),
        ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["config"] = json.loads(item.pop("config_json"))
        item["summary"] = json.loads(item.pop("summary_json")) if item.get("summary_json") else None
        item["blind_dates"] = bool(item["blind_dates"])
        out.append(item)
    return out


def get_experiment(db_path: Path, experiment_id: str) -> dict[str, Any] | None:
    with _reader(db_path) as conn:
        row = conn.execute("SELECT * FROM sim_experiments WHERE id = ?", (experiment_id,)).fetchone()
        if not row:
            return None
        runs = [dict(r) for r in conn.execute(
            """SELECT id, experiment_id, variant, ai_enabled, start_date, end_date, symbols_json,
                      starting_equity, ending_equity, net_pnl, return_pct, spy_return_pct, alpha_pct,
                      win_rate, profit_factor, expectancy_r, max_drawdown_pct, sharpe, sortino,
                      cost_drag_pct, avg_mfe_r, avg_mae_r, total_trades, trimmed_trades,
                      ai_vetoes, ai_veto_accuracy, metrics_json
               FROM sim_runs WHERE experiment_id = ? ORDER BY start_date, variant""",
            (experiment_id,),
        )]
    item = dict(row)
    item["config"] = json.loads(item.pop("config_json"))
    item["summary"] = json.loads(item.pop("summary_json")) if item.get("summary_json") else None
    item["blind_dates"] = bool(item["blind_dates"])
    for r in runs:
        r["symbols"] = json.loads(r.pop("symbols_json"))
        r["ai_enabled"] = bool(r["ai_enabled"])
        m = json.loads(r.pop("metrics_json"))
        r["trim_realized_pnl"] = m.get("trim_realized_pnl", 0.0)
        r["full_exit_realized_pnl"] = m.get("full_exit_realized_pnl", 0.0)
        r["ai_lift_pnl"] = m.get("ai_lift_pnl")
        r["modeled_options"] = bool(m.get("modeled_options"))
    item["runs"] = runs
    return item


def get_run_experiment_id(db_path: Path, run_id: str) -> str | None:
    with _reader(db_path) as conn:
        row = conn.execute("SELECT experiment_id FROM sim_runs WHERE id = ?", (run_id,)).fetchone()
    return str(row["experiment_id"]) if row else None


def get_run_detail(db_path: Path, run_id: str, *, limit: int = 500, offset: int = 0) -> dict[str, Any] | None:
    with _reader(db_path) as conn:
        row = conn.execute("SELECT * FROM sim_runs WHERE id = ?", (run_id,)).fetchone()
        if not row:
            return None
        total_rows = conn.execute("SELECT COUNT(*) FROM sim_trades WHERE run_id = ?", (run_id,)).fetchone()[0]
        trades = [dict(t) for t in conn.execute(
            "SELECT * FROM sim_trades WHERE run_id = ? ORDER BY id LIMIT ? OFFSET ?",
            (run_id, max(1, min(2000, int(limit))), max(0, int(offset))),
        )]
    item = dict(row)
    item["symbols"] = json.loads(item.pop("symbols_json"))
    item["metrics"] = json.loads(item.pop("metrics_json"))
    item["curve"] = json.loads(item.pop("curve_json"))
    item["ai_enabled"] = bool(item["ai_enabled"])
    for t in trades:
        t["is_trim"] = bool(t["is_trim"])
    item["trades"] = trades
    item["trades_total"] = int(total_rows)
    return item
