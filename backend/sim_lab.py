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
  continuous portfolios, and matched AI comparisons after costs.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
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

from . import costs, exits, legacy_intraday, multi_sleeve, risk, signal_core, universe, event_calendar, news_store
from .backtest import atr_series
from .horizons import INTERVAL_MINUTES, to_engine_bars
from .paper import stamp, transaction
from .sim_lab_ai import CausalAIAdvisor
from .sim_lab_book import LabBook, stock_friction, trial_risk
from .sim_lab_metrics import run_metrics, sessions, summarize as _summarize_experiment
from .sim_lab_signals import SignalSelector, cluster
from .timeframes import EASTERN, session_bounds

log = logging.getLogger("bullward.sim_lab")

MAX_WORKERS = min(12, max(1, (os.cpu_count() or 4) - 2))
DEFAULT_WORKERS = min(8, MAX_WORKERS)
SUPPORTED_INTERVALS = ("1m", "5m", "15m", "30m", "1h", "1d")
SUPPORTED_ENGINES = ("legacy_intraday", "multi_sleeve", "single_strategy", "auto_select", "options_sim")
SUPPORTED_GRANULARITIES = ("single_day", "multi_day", "walk_forward", "continuous")
SUPPORTED_AI_MODES = ("none", "ai", "paired_ab")
MAX_RUNS_PER_EXPERIMENT = 120
MAX_SYMBOLS_PER_EXPERIMENT = 40
MAX_ACTIVE_EXPERIMENTS = 2
WARMUP_BARS = {"1m": 320, "5m": 260, "15m": 220, "30m": 180, "1h": 160, "1d": 280}
POLICY_VERSION = 102
MULTI_SLEEVE_VERSION = 103  # repeats the forward comparison's checks at the open, other engines are unchanged
TRIALS = ("control", "A", "B", "C", "D")

# Active background cancel events by experiment_id (process-local).
_active_lock = threading.Lock()
_cancel_events: dict[str, threading.Event] = {}
_active_threads: dict[str, threading.Thread] = {}
_coverage_cache: dict[tuple[str, float], tuple[float, dict[str, Any]]] = {}


def policy_version(engine):
    """Saved results are comparable only under the same version."""
    return MULTI_SLEEVE_VERSION if engine == "multi_sleeve" else POLICY_VERSION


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
        "granularities": list(SUPPORTED_GRANULARITIES),
        "variants": list(TRIALS),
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


@lru_cache(maxsize=512)
def _warmup_start(start, interval):
    """First open needed for the rolling lookback, including short sessions."""
    remaining = 500 if interval == "1m" else WARMUP_BARS[interval]
    cursor = start
    for _ in range(440):
        cursor -= timedelta(days=1)
        if bounds := session_bounds(cursor):
            remaining -= _bars_in_session(bounds, interval)
            if remaining <= 0:
                break
    return cursor


def _bars_in_session(bounds, interval):
    return math.ceil((bounds[1] - bounds[0]).total_seconds() / (60 * INTERVAL_MINUTES[interval]))


def _next_bar(closed, interval):
    """Intended open, independent of which bars are actually in the cache."""
    if interval != "1d":
        return closed
    day = closed.astimezone(EASTERN).date()
    for i in range(1, 15):
        if bounds := session_bounds(day + timedelta(days=i)):
            return bounds[0]
    return None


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
    open_dt = datetime.combine(_warmup_start(start_date, interval), datetime.min.time(), UTC)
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
            source_interval = stored_iv
            if not rows and stored_iv == "30m":
                source_interval = "15m"
                rows = [dict(r) for r in conn.execute(
                    """SELECT ts_ms, open, high, low, close, volume FROM history_bars
                       WHERE symbol = ? AND interval = '15m' AND source = 'schwab' AND session = 'regular'
                         AND ts_ms >= ? AND ts_ms <= ?
                       ORDER BY ts_ms""",
                    (sym, open_ms, close_ms),
                )]
                eff_factor = 4 if interval == "1h" else 2
            else:
                eff_factor = factor
            if not rows:
                continue
            eng = to_engine_bars(rows, source_interval)
            now = datetime.now(UTC)
            eng = [item for item in eng if _bar_close_dt(
                datetime.fromisoformat(item["timestamp"]), source_interval,
                session_bounds(_bar_et_date(item))) <= now]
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
        self.normalized_daily = {}
        self._bars: dict[str, list[dict[str, Any]]] = {}
        self._ts: dict[str, list[int]] = {}
        for sym, series in bars_by_symbol.items():
            ordered = sorted((b for b in series if b.get("ended") is not False), key=_bar_ms)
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

    def window(self, start_date, end_date, interval):
        """Bound each job before pickling. Reset windows need only their own warm-up."""
        first = _warmup_start(start_date, interval)
        lo = int(datetime.combine(first, datetime.min.time(), EASTERN).timestamp() * 1000)
        hi = int(datetime.combine(end_date, datetime.max.time(), EASTERN).timestamp() * 1000)
        return {sym: self._bars[sym][bisect_right(ts, lo - 1):bisect_right(ts, hi)]
                for sym, ts in self._ts.items()}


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
    if granularity == "continuous":
        return [(days[0], days[-1])]
    if granularity == "single_day":
        if len(days) <= max_runs:
            return [(d, d) for d in days]
        # Evenly sample across the full range so regimes are well represented.
        step = (len(days) - 1) / max(1, max_runs - 1)
        picked = [days[round(i * step)] for i in range(max_runs)]
        return [(d, d) for d in dict.fromkeys(picked)]
    # Each session appears once, including the shorter final block.
    span = max(1, int(window_days))
    return [(days[i], days[min(len(days), i + span) - 1])
            for i in range(0, min(len(days), max_runs * span), span)]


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

_CONFIG_KEYS = {
    "variant", "delay_bars", "fresh_entries", "cooldown_bars", "risk_level", "risk_pct",
    "max_position_pct", "max_positions", "max_open_stop_risk", "daily_loss_limit",
    "strategy", "strategy_params", "auto_strategies", "intraday_config", "multi_sleeve_overrides",
    "allow_vertical_spreads", "option_dte", "option_stop_pct", "cost_mode", "cost_multiplier", "trim_preset",
}


def _validate_config(cfg, engine, interval):
    # Only strategy knobs are public. Market observations, costs paid to a
    # provider and evidence status can never be supplied in a request.
    if set(cfg) - _CONFIG_KEYS:
        raise SimLabError("Unknown Lab config field.")
    variant = cfg.get("variant", "control")
    if variant not in TRIALS or (engine != "multi_sleeve" and variant != "control"):
        raise SimLabError("Use control or a registered Multi-Sleeve trial (A, B, C, D).")
    if engine == "multi_sleeve" and interval != "1d":
        raise SimLabError("Multi-Sleeve requires daily candles.")
    if engine == "multi_sleeve" and "cooldown_bars" in cfg:
        raise SimLabError("Multi-Sleeve uses the trial's own session cooldown.")
    for key in ("fresh_entries", "allow_vertical_spreads"):
        if key in cfg and not isinstance(cfg[key], bool):
            raise SimLabError(f"{key} must be a boolean.")
    for key, low, high in (("delay_bars", 0, 1), ("cooldown_bars", 1, 500),
                           ("max_positions", 1, 40), ("option_dte", 2, 365)):
        if key in cfg and (type(cfg[key]) is not int or not low <= cfg[key] <= high):
            raise SimLabError(f"{key} must be an integer from {low} to {high}.")
    for key in ("risk_pct", "max_position_pct", "daily_loss_limit", "max_open_stop_risk", "option_stop_pct"):
        if key in cfg and (type(cfg[key]) not in (int, float) or not 0 < cfg[key] <= 1):
            raise SimLabError(f"{key} must be a fraction in (0, 1].")
    cost = cfg.get("cost_multiplier", 1)
    if type(cost) not in (int, float) or not 0 <= cost <= 100:
        raise SimLabError("Invalid cost multiplier.")
    if cfg.get("cost_mode", "default") not in costs.MODES:
        raise SimLabError("Invalid cost mode.")
    if cfg.get("risk_level", "balanced") not in risk.RISK_PROFILES:
        raise SimLabError("Invalid risk level.")
    for key in ("strategy_params", "multi_sleeve_overrides", "intraday_config"):
        if key in cfg and not isinstance(cfg[key], dict):
            raise SimLabError(f"{key} must be an object.")
    if "auto_strategies" in cfg and (not isinstance(cfg["auto_strategies"], list)
                                      or not 1 <= len(cfg["auto_strategies"]) <= 40):
        raise SimLabError("Specify 1 to 40 Auto strategies.")
    if engine == "legacy_intraday":
        legacy_intraday.resolve_config(cfg.get("intraday_config"))
    if engine in ("single_strategy", "auto_select", "options_sim"):
        SignalSelector(engine, cfg, "swing", interval)


def _load_actions(db_path, symbols, start, end, *, profile_id, interval):
    try:
        from .corporate_actions import load_actions
    except ModuleNotFoundError as exc:
        if exc.name != f"{__package__}.corporate_actions":
            raise
        return {"events": {}, "errors": ["Corporate action history is unavailable."]}
    return load_actions(db_path, symbols, start.isoformat(), end.isoformat(),
                        profile_id=profile_id, interval=interval)


def _load_news(db_path, symbols, start, end):
    """Use the later of observation and publication. Ignore backfilled judgments."""
    begin = (start - timedelta(days=4)).isoformat()
    until = (end + timedelta(days=1)).isoformat()
    verdicts = defaultdict(list)
    with _reader(db_path) as conn:
        for sym in symbols:
            rows = conn.execute(
                """SELECT as_of_utc, created_at, verdict, materiality, article_ids_json
                     FROM news_verdicts WHERE symbol=? AND as_of_utc>=? AND as_of_utc<? ORDER BY as_of_utc,id""",
                (sym, begin, until))
            for row in rows:
                parsed = news_store.verdict(row)
                context = parsed["context"]
                if context.get("side") not in (None, "long"):
                    continue
                known = max(news_store.moment(row[k]) for k in ("as_of_utc", "created_at"))
                if context.get("acts_from"):
                    known = max(known, news_store.moment(context["acts_from"]))
                bad = row["verdict"] == "adverse" and row["materiality"] == news_store.MATERIAL
                verdicts[sym].append((known, bad))
            verdicts[sym].sort(key=lambda x: x[0])
    return dict(verdicts)


def references(spec):
    """All symbols whose stored data one replay reads, not only the eligible ones."""
    symbols = spec["symbols"]
    found = set(symbols) | {"SPY"}
    if spec["engine"] == "multi_sleeve":
        found.update(universe.SECTOR_BY_SYMBOL[s] for s in symbols if s in universe.SECTOR_BY_SYMBOL)
        for config in (spec.get("config"), spec.get("compare_config")):
            found.update(multi_sleeve.resolve_config(
                overrides=(config or {}).get("multi_sleeve_overrides")).defensive_etfs)
    return sorted(found)


def _adverse(verdicts, now):
    active = {}
    covered = set()
    for sym, items in verdicts.items():
        idx = bisect_right(items, now, key=lambda item: item[0])
        if idx:
            at, bad = items[idx - 1]
            if now - at <= timedelta(hours=72):
                covered.add(sym)
                if bad:
                    active[sym] = {"as_of_utc": news_store.cutoff(at), "verdict": "adverse"}
    return active, covered


def _option_mark(lot, spot, at):
    if lot["instrument"] == "stock":
        return spot
    if at > lot["expiry_at"]:
        raise SimLabError("Missing pre-expiry option exit price. A later bar cannot price an expired option.")
    t = max(0., (lot["expiry_at"] - at).total_seconds() / (365 * 86400))
    def price(strike):
        return bs_option_price(spot, strike, t, lot["rv"], kind=lot["kind"])[0]
    mid = price(lot["strike"])
    return max(.01, mid - price(lot["cap_strike"])) if lot["cap_strike"] else mid


def _option_order(order, opening, opened, hist, cfg, interval, horizon, cost_mult):
    annual = 252. * 390 / INTERVAL_MINUTES[interval]
    rv = _realized_vol_causal([b["close"] for b in hist], annual_bars=annual)
    dte = cfg.get("option_dte", 30 if interval == "1d" else 5)
    day = opened.astimezone(EASTERN).date()
    expiry = day + timedelta(days=dte)
    if not session_bounds(expiry):
        expiry = risk.previous_trading_day(expiry)
    if expiry <= day or not session_bounds(expiry):
        return None  # the requested tenor would be an expired or 0DTE contract
    kind = "CALL" if order["direction"] >= 0 else "PUT"
    vertical = cfg.get("allow_vertical_spreads") and rv >= .32
    option = dict(instrument="option_spread" if vertical else "option", rv=rv, kind=kind,
                  expiry_at=session_bounds(expiry)[1], time_cutoff=risk.option_time_cutoff(expiry),
                  strike=round(opening * (.98 if kind == "CALL" else 1.02), 2),
                  cap_strike=round(opening * (1.06 if kind == "CALL" else .94), 2) if vertical else None)
    mid = _option_mark(option, opening, opened)
    spread = max(.01, mid * .015) * cost_mult
    stop_pct = cfg.get("option_stop_pct", .35)
    scale_out = _option_scale_out(stop_pct, cfg.get("trim_preset"), trim_early=order.get("ai_verdict") == "trim_early")
    order["stop_distance"] = max(.02, (mid + spread) * stop_pct)
    order["profile"] = exits.ExitProfile(
        horizon=horizon, stop_atr=1., target_atr=None if scale_out else .50 / max(.05, stop_pct),
        trail_atr=.55 if scale_out else None, breakeven_after_r=.85 if scale_out else None,
        scale_out=scale_out, flatten="session_close" if interval != "1d" else "none")
    return option, mid, spread


def _exit_context(selector, lot, hist, at, adverse, errors, calendar):
    """All current-candle inputs here are available at the close only."""
    ctx = selector.exit_inputs(lot, hist) if selector else {}
    if selector and lot["profile"].event_exit != "none":
        # The verdicts are adverse for a long stock. They say nothing against a put.
        verdict = adverse.get(lot["symbol"]) if lot["direction"] > 0 else None
        material = bool(verdict and news_store.moment(verdict["as_of_utc"]) >
                        news_store.moment(lot["entry_time"]))
        ctx["event"] = exits.event_state(at, lot["symbol"], calendar, material)
    return ctx


def _history(store, symbol, now_ms, count, splits):
    """Apply a raw split to *prior* indicator history only from its effective date."""
    hist = store.slice_through(symbol, now_ms, max_bars=count)
    for effective, factor in splits.get(symbol, ()):
        if not hist or _bar_ms(hist[0]) >= effective:
            continue
        hist = [dict(b, **{k: b[k] / factor for k in ("open", "high", "low", "close")},
                     volume=b["volume"] * factor if b.get("volume") else None)
                if _bar_ms(b) < effective else b for b in hist]
    return hist


def _timeline(bars, symbols, interval, start, end, references=()):
    """Use the union of observed opens, including SPY-only dates. Never pad prices."""
    timeline = defaultdict(dict)
    observed = defaultdict(Counter)
    clean = {}
    warmup_start = _warmup_start(start, interval)
    required = set(symbols).union(references)
    for sym, series in bars.items():
        accepted = {}
        for b in series:
            day = _bar_et_date(b)
            if day < warmup_start or day > end or b.get("ended") is False:
                continue
            bounds = session_bounds(day)
            if not bounds:
                continue
            at = datetime.fromtimestamp(_bar_ms(b) / 1000, UTC)
            if interval == "1d" and at != bounds[0]:
                at = bounds[0]
                b = dict(b, timestamp=news_store.cutoff(at), ts_ms=int(at.timestamp() * 1000))
            if not bounds[0] <= at < bounds[1] or (at - bounds[0]) % timedelta(minutes=INTERVAL_MINUTES[interval]):
                continue
            if any(not math.isfinite(b[k]) or b[k] <= 0 for k in ("open", "high", "low", "close")):
                continue
            ts = _bar_ms(b)
            if ts not in accepted:
                observed[sym][day] += 1
            accepted[ts] = b
            if day >= start and sym in symbols:
                timeline[ts][sym] = b
        clean[sym] = list(accepted.values())
    gaps, warmup_gaps = defaultdict(list), defaultdict(list)
    for day in sessions(warmup_start, end):
        count = _bars_in_session(session_bounds(day), interval)
        for sym in required:
            if observed[sym][day] != count:
                (gaps if day >= start else warmup_gaps)[sym].append(day)
    return CausalBarStore(clean), timeline, gaps, warmup_gaps


def _multi_candidates(store, ts, closed, book, cfg, ms, variant, peak, entry_state, symbols, splits,
                      pending_entries, pending_exits, news, errors):
    """Pass reference history separately from the list of eligible stocks."""
    bars = {s: h for s in store.symbols if (h := _history(store, s, ts, 280, splits))}
    # Split-adjusted copies are transient. Never share their cache with raw observations.
    for symbol, window in bars.items():
        if not splits.get(symbol):
            bars[symbol] = multi_sleeve.ReplayWindow(window, store.normalized_daily)
    eligible = {s for s in symbols if s in bars and _bar_ms(bars[s][-1]) == ts}
    equity = book.equity(lambda p: book.marks[p["symbol"]])
    statuses = {s: event_calendar.blackout_status(s, closed, earnings_dates={},
                window_trading_days=ms.blackout_trading_days) for s in symbols}
    if any(row["status"] == "calendar_unavailable" for row in statuses.values()):
        errors.add("Point-in-time earnings or event history is incomplete.")
    adverse, covered = _adverse(news, closed)
    if not eligible.issubset(covered):
        errors.add("Point-in-time news verdict coverage is incomplete.")
    # Preserve the existing control call signature. Filter references out of
    # the accepted entries even if a control implementation ranks them.
    extra = {} if variant == "control" else dict(
        variant=variant, peak_equity=peak, history_only=True, entry_state=entry_state, entry_symbols=eligible)
    plan = multi_sleeve.evaluate_portfolio(
        closed, bars, equity=equity, cash=book.cash, config=ms, open_positions=book.allocator_positions(),
        working_buy_risk=sum((order.get("quantity") or 0) * order.get("stop_distance", 0)
                             for order in pending_entries.values() if order["playbook"] != "defensive"),
        event_statuses=statuses, adverse_news=adverse, **extra)
    for skip in plan.get("skipped", ()):
        book.skips[skip.get("reason") or "allocator"] += 1
    for decision in plan.get("exits", ()):
        sym = decision["symbol"]
        if sym in book.lots:
            pending_entries.pop(sym, None)
            if sym not in pending_exits or decision.get("quantity") is None:
                pending_exits[sym] = dict(reason=decision.get("reason") or "allocator_exit",
                                          quantity=decision.get("quantity"))
    proposals = list(plan.get("entries", ()))
    fund = plan.get("defensive_allocation")
    if fund and fund.get("symbol") in ms.defensive_etfs:
        sym = fund["symbol"]
        delta = fund["quantity"] - book.units(sym)
        if delta < 0 and sym not in pending_exits:
            pending_exits[sym] = dict(reason="defensive_rebalance", quantity=-delta)
            pending_entries.pop(sym, None)
        elif delta > 0:
            proposals.append(dict(fund, quantity=delta, sleeve="defensive"))
    candidates = []
    for item in proposals:
        sym = item["symbol"]
        sleeve = item.get("sleeve", "momentum")
        core = sleeve == "spy_core"
        defense = sleeve == "defensive"
        if (core and (sym != "SPY" or variant not in ("B", "C", "D"))
                or defense and sym not in ms.defensive_etfs
                or not core and not defense and sym not in eligible):
            continue
        if sym in pending_exits or sym in pending_entries or sym not in bars or _bar_ms(bars[sym][-1]) != ts:
            continue
        if sym in book.lots and (not (core or defense) or book.lots[sym][0]["playbook"] != sleeve):
            continue
        hist = bars[sym]
        prof = (exits.ExitProfile.from_dict(item["exit_profile"]) if item.get("exit_profile")
                else multi_sleeve.sleeve_profile(sleeve, ms))
        distance = item.get("stop_distance")
        if defense:
            # Only the exempt cash ETFs use the allocator's rebalance exits.
            distance = hist[-1]["close"] * .01
        if not distance:
            atr = atr_series(hist, 14)[-1]
            if not atr:
                continue
            distance = atr * prof.stop_atr
        cap = min(ms.max_position_pct, cfg.get("max_position_pct", 1.))
        if core and variant == "D":
            cap = min(.60, cfg.get("max_position_pct", .60))
        if core and variant != "D":
            cap = min(.20, cap)
        qty = item.get("quantity")
        weight = item.get("target_weight")
        # A core purchase is an increment. Some allocators also provide a
        # full post-trade target. Never buy more than the proposed increment.
        incremental = core and bool(book.units(sym))
        if incremental and qty is not None and weight is not None:
            full = (qty + book.units(sym)) * hist[-1]["close"] / equity if equity > 0 else 0
            if weight >= full - 1e-8:
                incremental = False
        atr = distance / prof.stop_atr
        limit = item.get("limit_price")
        if variant != "control" and sleeve in multi_sleeve.STOCK_SLEEVES:
            # Never follow an active setup more than one ATR beyond its signal close.
            limit = min(limit or math.inf, hist[-1]["close"] + atr)
        candidates.append(dict(
            symbol=sym, playbook=sleeve, direction=1, strength=float(item.get("score") or 0.),
            regime=(plan.get("macro_regime") or {}).get("label", "unknown"),
            risk_pct=trial_risk(ms, peak, cfg.get("risk_pct", 1.), variant), max_position_pct=cap,
            quantity=qty, target_weight=weight, incremental=incremental,
            limit_price=limit, stop_distance=distance, macro=plan.get("macro_regime"),
            profile=prof, atr=atr, hist=hist))
    return candidates


def _room_at_open(book, order, reference, one_way, store, before, splits, ms, variant, peak, mark):
    """Repeat the allocator's capacity check on the actual fill, as the forward comparison does."""
    positions = book.allocator_positions()
    for symbol, held in positions.items():
        held["mark"] = mark(book.lots[symbol][0])
    sym = order["symbol"]
    history = {s: _history(store, s, before, 280, splits) for s in {sym, *positions}}
    return multi_sleeve.entry_capacity(
        sym, order["playbook"], reference + one_way, order["stop_distance"], variant=variant, config=ms,
        equity=book.equity(mark) - one_way * (order["quantity"] or 0), cash=book.cash, peak_equity=peak,
        history=history, positions=positions, macro=order["macro"], one_way=one_way, history_only=True)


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
    _actions: dict | None = None,
    _news: dict | None = None,
) -> dict[str, Any]:
    """One uninterrupted cash book. Only private worker inputs carry observed market facts."""
    from .benchmark import SpyLedger
    cfg = dict(config or {})
    _validate_config(cfg, engine, interval)
    variant = cfg.get("variant", "control")
    modeled = engine == "options_sim"
    horizon = "swing" if interval == "1d" else ("scalp" if interval in ("1m", "5m") else "intraday")
    ms = (multi_sleeve.resolve_config(cfg.get("risk_level", "balanced"), cfg.get("multi_sleeve_overrides"))
          if engine == "multi_sleeve" else None)
    legacy = legacy_intraday.resolve_config(cfg.get("intraday_config")) if engine == "legacy_intraday" else None
    selector = None if ms else SignalSelector(engine, cfg, horizon, interval)
    calendar = exits.load_event_calendar() if selector else []
    policy = ms or legacy
    max_positions = min(cfg.get("max_positions", 40), policy.max_positions) if policy else cfg.get("max_positions", 6)
    max_stop = min(cfg.get("max_open_stop_risk", 1.), policy.max_open_stop_risk if policy else 1.)
    # The forward comparison has no daily limit. It decides once per session, right after the open.
    daily_limit = (min(cfg.get("daily_loss_limit", 1.), legacy.daily_loss_limit) if legacy
                   else cfg.get("daily_loss_limit", 1. if ms else .08))
    cost_mult = float(cfg.get("cost_multiplier", 1.))
    gate = variant != "control" if ms else cfg.get("fresh_entries") is True
    profiles = costs.resolve_profiles(bars_by_symbol, cfg.get("cost_mode", "default"))
    book = LabBook(float(starting_equity), profiles, cost_mult)
    watched = set(symbols) | {"SPY"}
    references = set()
    if ms:
        watched.update(ms.defensive_etfs)
        references.update(universe.SECTOR_BY_SYMBOL[s] for s in symbols if s in universe.SECTOR_BY_SYMBOL)
    store, timeline, gaps, warmup_gaps = _timeline(
        bars_by_symbol, watched, interval, start_date, end_date, references)
    times = sorted(timeline)
    if not times or not any(set(bar_map).intersection(symbols) for bar_map in timeline.values()):
        raise SimLabError("No cached sessions for the selected instruments and dates.")
    errors = set((_actions or {}).get("errors", ()))
    if _actions is None:
        errors.add("Corporate action coverage unavailable. No dividends or splits assumed.")
    if modeled:
        errors.add("Modeled option prices are research only. Executable quote evidence is required.")
    if cost_mult < 1:
        errors.add("Reduced trading costs are for sensitivity analysis only.")
    for sym, missing in gaps.items():
        errors.add(f"{sym} missing or incomplete for {len(missing)} session(s), first {missing[0]}.")
    for sym, missing in warmup_gaps.items():
        errors.add(f"{sym} warm-up missing or incomplete for {len(missing)} session(s), first {missing[0]}.")
    events = (_actions or {}).get("events", {})
    event_days = iter(sorted(d for d in events if start_date.isoformat() <= d <= end_date.isoformat()))
    next_event = next(event_days, None)
    splits = defaultdict(list)
    # Earlier ex-dates affect the indicator price basis only. A new window
    # cannot inherit cash entitlements or apply a split to its initial shares.
    for effective, changes in sorted(events.items()):
        if effective >= start_date.isoformat():
            break
        for sym, action in changes.items():
            if action.get("split", 1.) != 1:
                midnight = datetime.fromisoformat(effective).replace(tzinfo=EASTERN)
                splits[sym].append((int(midnight.timestamp() * 1000), action["split"]))
    pending_entries, pending_exits, entry_state = {}, {}, {}
    curve, daily, exposure = [], [], []
    spy = None
    spy_last = {_bar_et_date(timeline[ts]["SPY"]): ts for ts in times if "SPY" in timeline[ts]}
    peak = last_equity = float(starting_equity)
    day = None
    triage = None
    vetoes = 0
    ai_start = ai_advisor.stats.modeled_cost_usd if ai_advisor else 0.
    spent_start = ai_advisor.stats.spent_usd if ai_advisor else 0.
    ai_skips = (ai_advisor.stats.budget_skips + ai_advisor.stats.errors) if ai_advisor else 0

    def charge_ai():
        if ai_advisor:
            spent = ai_advisor.stats.modeled_cost_usd - ai_start
            book.cash -= spent - book.costs["ai"]
            book.costs["ai"] = spent

    def price(lot, opening=False):
        sym = lot["symbol"]
        spot = bar_map[sym]["open"] if opening and sym in bar_map else book.marks[sym]
        return _option_mark(lot, spot, opened if opening else closed)

    def at_open(lot):
        return price(lot, True)

    def record_exit(sym, at):
        if sym not in book.lots:
            pending_entries.pop(sym, None)
            pending_exits.pop(sym, None)
            if selector:
                selector.exited(sym, at)

    for ts in times:
        if cancel_ev and cancel_ev.is_set():
            break
        bar_map = timeline[ts]
        opened = datetime.fromtimestamp(ts / 1000, UTC)
        today = opened.astimezone(EASTERN).date()
        bounds = session_bounds(today)
        closed = _bar_close_dt(opened, interval, bounds)
        if day != today:
            day = today
            day_floor = last_equity * (1 - daily_limit)
            blocked = False
            triage = None
            while next_event and next_event <= day.isoformat():
                changes = events[next_event]
                book.actions(changes, next_event, pending_entries, pending_exits, errors)
                for sym, action in changes.items():
                    if action.get("split", 1.) != 1:
                        splits[sym].append((ts, action["split"]))
                next_event = next(event_days, None)
            book.actions({}, day.isoformat(), pending_entries, pending_exits, errors)

        # The overnight gap belongs to this session. Risk exits always run.
        blocked |= book.equity(at_open) <= day_floor
        for sym in list(pending_exits):
            if sym not in bar_map or sym not in book.lots:
                continue
            decision = pending_exits.pop(sym)
            book.reduce(sym, at_open, news_store.cutoff(opened), decision["reason"], decision.get("quantity"))
            record_exit(sym, opened)
        if ms:
            # Protect every position before buying. A core purchase must not follow a stop at the same open.
            for sym in [s for s in book.lots if s in bar_map]:
                if book.stop_at_open(sym, bar_map[sym]["open"], news_store.cutoff(opened)):
                    if sym in pending_entries:
                        book.skips["stopped_at_open"] += 1
                    record_exit(sym, opened)
        adverse_open = _adverse(_news or {}, opened)[0] if ms else {}
        for sym in list(pending_entries):
            order = pending_entries[sym]
            if sym not in bar_map or order["due"] != opened:
                del pending_entries[sym]
                book.skips["expired"] += 1
                continue
            if order["delay"]:
                order["delay"] -= 1
                order["due"] = _next_bar(closed, interval)
                continue
            del pending_entries[sym]
            blocked |= book.equity(at_open) <= day_floor
            if blocked:
                book.skips["daily_loss"] += 1
                continue
            if interval != "1d" and (order["day"] != day or opened >= bounds[1] - timedelta(minutes=5)):
                book.skips["expired"] += 1
                continue
            if sym not in book.lots and len(book.lots) >= max_positions:
                book.skips["slots"] += 1
                continue
            if legacy and sum(cluster(s) == cluster(sym) for s in book.lots) >= legacy.cluster_cap:
                book.skips["cluster"] += 1
                continue
            if ms:
                event = event_calendar.blackout_status(sym, opened, earnings_dates={},
                                                       window_trading_days=ms.blackout_trading_days)
                if event["blocked"] or sym in adverse_open:
                    book.skips["event_or_news"] += 1
                    continue
                order["risk_pct"] = trial_risk(ms, peak, order["risk_pct"], variant)
            elif order["profile"].event_exit != "none" and exits.event_state(opened, sym, calendar) == "flatten":
                book.skips["event_window"] += 1
                continue
            reference = bar_map[sym]["open"]
            option = None
            if modeled:
                hist = _history(store, sym, ts - 1, 60, splits)
                quote = _option_order(order, reference, opened, hist, cfg, interval, horizon, cost_mult)
                if quote is None:
                    book.skips["expired_option"] += 1
                    continue
                option, reference, spread = quote
                slip = 0.
            else:
                spread, slip = stock_friction(profiles[sym], reference, cost_mult)
            if ms:
                room, refusal = _room_at_open(book, order, reference, spread + slip, store, ts - 1, splits, ms,
                                              variant, peak, at_open)
                if not room:
                    book.skips[refusal] += 1
                    continue
                if order["quantity"] is not None:
                    # The weight already set this quantity at the signal. Applied again, any small gap up drops a share.
                    order.update(quantity=min(room, order["quantity"]), target_weight=None)
            book.buy(order, news_store.cutoff(opened), reference, spread, slip, at_open,
                     max_stop_risk=max_stop, friction_gate=gate, option=option)

        eq_open = book.equity(at_open)
        blocked |= eq_open <= day_floor
        exposure.append(book.value(at_open) / eq_open if eq_open > 0 else 0.)
        adverse_close = _adverse(_news or {}, closed)[0] if selector else {}
        for sym in list(book.lots):
            if sym not in bar_map:
                continue
            bar = bar_map[sym]
            hist = _history(store, sym, ts, WARMUP_BARS[interval], splits)
            atr = atr_series(hist, 14, live_rules=True)[-1] if ms else None
            for lot in list(book.lots[sym]):
                eval_bar = bar
                if modeled:
                    mids = {key: _option_mark(lot, bar[key], opened if key == "open" else closed)
                            for key in ("open", "high", "low", "close")}
                    eval_bar = dict(mids, high=max(mids.values()), low=min(mids.values()))
                context = _exit_context(selector, lot, hist, closed, adverse_close, errors, calendar)
                if ms:
                    context["cost_allowance_per_unit"] = 2 * (lot["entry_spread"] + lot["entry_slip"])
                deferred = book.step(lot, eval_bar, closed, bounds, atr=atr, **context)
                if deferred:
                    pending_exits[sym] = dict(reason=deferred)
            book.sync_core(sym)
            record_exit(sym, closed)

        book.marks.update({s: b["close"] for s, b in bar_map.items()})
        if ts == times[-1]:
            for sym in list(book.lots):
                if sym in bar_map:
                    book.reduce(sym, price, news_store.cutoff(closed), "window_end")
                else:
                    errors.add(f"{sym} had no final price. Open position marked at prior close.")
        equity = book.equity(price)
        blocked |= equity <= day_floor
        candidates = []
        if ts != times[-1] and ms:
            candidates = _multi_candidates(store, ts, closed, book, cfg, ms, variant, max(peak, equity), entry_state,
                                           symbols, splits, pending_entries, pending_exits, _news or {}, errors)
        elif ts != times[-1]:
            for sym in sorted(set(symbols) & bar_map.keys()):
                if not selector.fresh and (sym in book.lots or sym in pending_entries or blocked):
                    continue
                warmup = WARMUP_BARS[interval]
                if legacy and interval == "1m":
                    warmup = 500  # full current session plus the prior close
                hist = _history(store, sym, ts, warmup, splits)
                if len(hist) < 25:
                    continue
                candidate = selector.select(sym, hist, closed, book.skips)
                if not candidate or sym in book.lots or sym in pending_entries:
                    continue
                if interval != "1d" and closed >= bounds[1] - timedelta(minutes=5):
                    continue
                atr = atr_series(hist, 14)[-1]
                if atr and atr > 0:
                    candidates.append(dict(candidate, symbol=sym, atr=atr, hist=hist))
            candidates.sort(key=lambda c: (-c["strength"], c["symbol"], c["playbook"]))

        if blocked:
            book.skips["daily_loss"] += len(candidates) + len(pending_entries)
            pending_entries.clear()
        else:
            for order in candidates:
                sym = order["symbol"]
                if sym in pending_entries or sym in pending_exits:
                    continue
                hist = order.pop("hist")
                if not ms:
                    order["max_position_pct"] = min(order["max_position_pct"], cfg.get("max_position_pct", 1.))
                    order["risk_pct"] = min(order["risk_pct"], cfg.get("risk_pct", 1.))
                order["profile"] = exits.apply_trim_preset(order["profile"], cfg.get("trim_preset"))
                if ai_advisor and order["playbook"] != "defensive":
                    if triage is None:
                        recent = _history(store, "SPY", ts, 30, splits)
                        change = 100 * (recent[-1]["close"] / recent[0]["close"] - 1) if recent else 0.
                        triage, _ = ai_advisor.triage_session(as_of=closed, snapshot={
                            "benchmark_recent_return_pct": change, "open_positions": len(book.lots),
                            "equity_vs_start_pct": 100 * (equity / starting_equity - 1)})
                        charge_ai()
                    last = hist[-1]
                    unavailable = ai_advisor.stats.unavailable_reviews
                    verdict, _ = ai_advisor.review_entry(
                        as_of=closed, symbol=sym, playbook=order["playbook"], triage=triage,
                        side="long" if order["direction"] > 0 else "short", signal_strength=order["strength"],
                        features={"atr_pct": order["atr"] / last["close"] * 100,
                                  "target_weight": order.get("target_weight"),
                                  "recent_5bar_return_pct": 100 * (last["close"] / hist[-6]["close"] - 1)
                                  if len(hist) >= 6 else None,
                                  "bar_range_vs_atr": (last["high"] - last["low"]) / order["atr"],
                                  "open_positions": len(book.lots)})
                    charge_ai()
                    if ai_advisor.stats.unavailable_reviews > unavailable:
                        book.skips["ai_unavailable"] += 1
                        continue
                    if verdict.decision == "veto":
                        vetoes += 1
                        continue
                    if verdict.decision == "trim_early":
                        order["profile"] = exits.apply_trim_preset(order["profile"], "conservative_lock")
                    order.update(ai_verdict=verdict.decision, ai_reason=verdict.rationale)
                pending_entries[sym] = dict(order, delay=cfg.get("delay_bars", 0), day=day,
                                            due=_next_bar(closed, interval))

        last_equity = book.equity(price)
        peak = max(peak, last_equity)
        if last_equity <= day_floor:
            blocked = True
            book.skips["daily_loss"] += len(pending_entries)
            pending_entries.clear()
        spy_eq = price_eq = None
        if "SPY" in bar_map:
            spy_bar = bar_map["SPY"]
            if spy is None:
                spy = SpyLedger(starting_equity, spy_bar["open"])
            action = events.get(str(day), {}).get("SPY", {})
            spy_eq, price_eq = spy.mark(str(day), spy_bar["close"], dividend=action.get("cash", 0.),
                                       split=action.get("split", 1.), final=ts == spy_last[day])
        curve.append(dict(t=news_store.cutoff(closed), equity=last_equity, spy_equity=spy_eq,
                          spy_price_equity=price_eq, cash=book.cash, receivable=sum(book.receivables.values())))
        row = dict(date=str(day), equity=last_equity, spy_equity=spy_eq, spy_price_equity=price_eq)
        if daily and daily[-1]["date"] == row["date"]:
            daily[-1] = row
        else:
            daily.append(row)
    if not curve:
        raise SimLabError("Simulation cancelled before the first close.")
    ai_complete = not ai_advisor or ai_advisor.stats.budget_skips + ai_advisor.stats.errors == ai_skips
    if not ai_complete:
        errors.add("AI coverage incomplete. Some reviews were unavailable or over budget.")
    metrics = run_metrics(book, starting_equity, curve, daily, exposure, errors, modeled=modeled,
                          variant=variant, ai_vetoes=vetoes, peak=peak)
    expected = sessions(start_date, end_date)
    missing = {d for days in gaps.values() for d in days}
    if missing or _actions is None or _actions.get("errors"):
        # Preserve diagnostics in the blocked benchmark report. Headline
        # comparisons require the full interval and known distributions.
        metrics.update(spy_return_pct=None, alpha_pct=None)
    metrics.update(missing_sessions=len(missing),
                   warmup_missing_sessions=len({d for days in warmup_gaps.values() for d in days}),
                   warmup_missing_by_symbol={s: len(v) for s, v in sorted(warmup_gaps.items())},
                   missing_by_symbol={s: len(v) for s, v in sorted(gaps.items())},
                   ai_coverage_complete=ai_complete,
                   ai_spent_usd=round(ai_advisor.stats.spent_usd - spent_start, 8) if ai_advisor else 0.,
                   truncated=bool(expected and (expected[0] in missing or expected[-1] in missing)),
                   net_pnl_usd=round(last_equity - starting_equity, 8), delay_bars=cfg.get("delay_bars", 0),
                   fresh_entries=gate, policy_version=policy_version(engine))
    if len(curve) > 400:
        step = (len(curve) - 1) / 399.0
        curve = [curve[round(i * step)] for i in range(400)]
    return dict(start_date=start_date.isoformat(), end_date=end_date.isoformat(), symbols=list(symbols),
                metrics=metrics, curve=curve, trades=book.trades)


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
        _actions=job["actions"], _news=job["news"],
    )
    return job["meta"], result


# --------------------------------------------------------------------------- Experiment persistence & async execution

def _save_run(db_path: Path, experiment_id: str, meta: dict[str, Any], result: dict[str, Any]) -> str:
    run_id = uuid4().hex
    m = result["metrics"]
    # v22 stores the fill columns separately. Preserve additional evidence in
    # the same transaction without rewriting existing rows or changing DDL.
    extras = [{k: tr[k] for k in ("entry_id", "gross_pnl", "trading_costs", "dividend", "risk_dollars",
                                  "holding_minutes", "regime", "cluster", "signal_strength") if k in tr}
              for tr in result["trades"]]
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
                json.dumps(dict(m, _fills=extras), separators=(",", ":")), json.dumps(result["curve"], separators=(",", ":")),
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


def _execute_experiment(
    db_path: Path,
    experiment_id: str,
    spec: dict[str, Any],
    cancel_ev: threading.Event,
    mock_ai_fn=None,
    *,
    profile_id: str,
) -> None:
    advisor = None
    try:
        with transaction(db_path) as conn:
            conn.execute("UPDATE sim_experiments SET status = 'running' WHERE id = ?", (experiment_id,))
        symbols = list(spec["symbols"])
        interval = spec["interval"]
        start_d = date.fromisoformat(spec["start_date"])
        end_d = date.fromisoformat(spec["end_date"])
        wanted = references(spec)
        bars = load_bars_bundle(db_path, wanted, interval, start_d, end_d)
        store = CausalBarStore(bars)
        days = store.trading_days(symbols, start_d, end_d)
        windows = plan_windows(days, granularity=spec["granularity"], window_days=spec["window_days"],
                               max_runs=spec["max_runs"])
        if spec["granularity"] == "continuous" and windows:
            windows = [(start_d, end_d)]
        if not windows:
            raise SimLabError("No cached trading sessions found in that date range and interval.")
        actions = _load_actions(db_path, wanted, _warmup_start(start_d, interval), end_d,
                                profile_id=profile_id, interval=interval)
        news = _load_news(db_path, wanted, start_d, end_d)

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
            window_bars = store.window(w_start, w_end, interval) if len(windows) > 1 else bars
            for var_name, use_ai, v_cfg in variants:
                entry = {
                    "actions": actions, "news": news,
                    "meta": {"variant": var_name, "ai_enabled": use_ai},
                    "bars": window_bars, "symbols": symbols, "engine": spec["engine"], "interval": interval,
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
            if (workers > 1 and len(non_ai_jobs) > 1) or threading.current_thread().name.startswith("sim-lab-"):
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
                    _actions=job["actions"], _news=job["news"],
                )
                if not cancel_ev.is_set():
                    _save_run(db_path, experiment_id, job["meta"], result)
            ai_spent = advisor.stats.spent_usd

        with _reader(db_path) as conn:
            saved_runs = [dict(r) for r in conn.execute(_RUN_PROJECTION, (experiment_id,))]
        summary = _summarize_experiment(saved_runs, spec)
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
                "UPDATE sim_experiments SET status = 'failed', ai_spent_usd = ?, error = ?, finished_at = ? WHERE id = ?",
                (advisor.stats.spent_usd if advisor else 0., str(exc)[:500], stamp(datetime.now(UTC)), experiment_id),
            )
    finally:
        with _active_lock:
            _cancel_events.pop(experiment_id, None)
            _active_threads.pop(experiment_id, None)


def recover_orphans(db_path: Path):
    """The Lab's worker threads cannot survive a workstation restart."""
    with _active_lock, transaction(db_path) as conn:
        active = tuple(_active_threads)
        exclude = " AND id NOT IN (" + ",".join("?" for _ in active) + ")" if active else ""
        return conn.execute(
            """UPDATE sim_experiments SET status='failed', finished_at=?,
                      error='Lab worker interrupted by a restart. Saved runs retained.'
               WHERE status IN ('queued','running')""" + exclude,
            (stamp(datetime.now(UTC)), *active),
        ).rowcount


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
    _validate_config(config or {}, engine, interval)
    if compare_config:
        if ai_mode == "paired_ab":
            raise SimLabError("Paired AI requires identical strategy settings.")
        _validate_config({**(config or {}), **compare_config}, engine, interval)
    clean_symbols = list(dict.fromkeys(universe.normalize_ticker(s) for s in symbols if str(s).strip()))[:MAX_SYMBOLS_PER_EXPERIMENT]
    if not clean_symbols:
        raise SimLabError("Select at least one symbol.")
    s_date, e_date = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if s_date.year < 1900 or e_date.year > 2200 or e_date.year - s_date.year > 100:
        raise SimLabError("Unsupported research date range.")
    if s_date > e_date:
        raise SimLabError("start_date must be on or before end_date.")
    eff_workers = max(1, min(MAX_WORKERS, int(workers)))
    exp_id = "sim_" + uuid4().hex
    spec = {
        "continuous": granularity == "continuous", "policy_version": policy_version(engine),
        "engine": engine, "granularity": granularity, "interval": interval, "symbols": clean_symbols,
        "start_date": s_date.isoformat(), "end_date": e_date.isoformat(), "window_days": max(1, int(window_days)),
        "max_runs": max(1, min(MAX_RUNS_PER_EXPERIMENT, int(max_runs))),
        "starting_equity": float(starting_equity), "ai_mode": ai_mode, "blind_dates": bool(blind_dates),
        "ai_budget_usd": max(0.0, min(25.0, float(ai_budget_usd))), "workers": eff_workers,
        "config": dict(config or {}), "compare_config": dict(compare_config) if compare_config else None,
    }
    created = stamp(datetime.now(UTC))
    cancel_ev = threading.Event()
    if not synchronous:
        thread = threading.Thread(
            target=_execute_experiment,
            args=(Path(db_path), exp_id, spec, cancel_ev, mock_ai_fn),
            kwargs={"profile_id": str(profile_id)},
            name=f"sim-lab-{exp_id[:10]}",
            daemon=True,
        )
        # A registered thread reserves its slot even before start() runs.
        with _active_lock:
            if len(_active_threads) >= MAX_ACTIVE_EXPERIMENTS:
                raise SimLabError(f"At most {MAX_ACTIVE_EXPERIMENTS} background Lab experiments can run concurrently. Wait or cancel one first.")
            _cancel_events[exp_id] = cancel_ev
            _active_threads[exp_id] = thread

    inserted = False
    try:
        with transaction(db_path) as conn:
            conn.execute(
                """INSERT INTO sim_experiments (
                    id, profile_id, name, mode, granularity, interval, ai_mode, blind_dates,
                    ai_budget_usd, ai_spent_usd, workers, config_json, status, progress_done, progress_total, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?, 'queued', 0, 0, ?)""",
                (
                    exp_id, str(profile_id), name.strip()[:120] or f"{engine} {interval}",
                    engine, "multi_day" if granularity == "continuous" else granularity, interval, ai_mode, int(bool(blind_dates)),
                    spec["ai_budget_usd"], eff_workers, json.dumps(spec, separators=(",", ":")), created,
                ),
            )
        inserted = True
        if not synchronous:
            thread.start()
    except Exception:
        if not synchronous:
            with _active_lock:
                _cancel_events.pop(exp_id, None)
                _active_threads.pop(exp_id, None)
            if inserted:
                with transaction(db_path) as conn:
                    conn.execute("""UPDATE sim_experiments SET status='failed', finished_at=?, error='Worker could not start.'
                                    WHERE id=? AND status='queued'""", (stamp(datetime.now(UTC)), exp_id))
        raise
    if synchronous:
        _execute_experiment(Path(db_path), exp_id, spec, cancel_ev, mock_ai_fn=mock_ai_fn,
                            profile_id=str(profile_id))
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


_RUN_PROJECTION = """
    SELECT id, experiment_id, variant, ai_enabled, start_date, end_date, symbols_json,
           starting_equity, ending_equity, net_pnl, return_pct, spy_return_pct, alpha_pct,
           win_rate, profit_factor, expectancy_r, max_drawdown_pct, sharpe, sortino,
           cost_drag_pct, avg_mfe_r, avg_mae_r, total_trades, trimmed_trades,
           ai_vetoes, ai_veto_accuracy, json_remove(metrics_json, '$._fills') AS metrics_json
    FROM sim_runs WHERE experiment_id = ? ORDER BY start_date, variant
"""


def _experiment_item(conn, row, *, detail):
    item = dict(row)
    cfg = item["config"] = json.loads(item.pop("config_json"))
    summary = json.loads(item.pop("summary_json") or "{}")
    item["blind_dates"] = bool(item["blind_dates"])
    if cfg.get("continuous"):
        item["granularity"] = "continuous"
    runs = []
    if detail or (summary and summary.get("summary_version") != POLICY_VERSION):
        runs = [dict(r) for r in conn.execute(_RUN_PROJECTION, (item["id"],))]
        for r in runs:
            m = r["metrics"] = json.loads(r.pop("metrics_json"))
            if "entry_wins_usd" not in m and detail:
                # v22 omitted entry_id. Its simulator held at most one lot
                # per symbol/open, so the indexed fills recover each entry.
                totals = conn.execute("""
                    SELECT SUM(MAX(pnl,0)), SUM(MAX(-pnl,0)) FROM (
                        SELECT SUM(realized_pnl) pnl FROM sim_trades
                         WHERE run_id=? GROUP BY symbol, entry_time)""", (r["id"],)).fetchone()
                m.update(entry_wins_usd=totals[0] or 0., entry_losses_usd=totals[1] or 0.)
        if runs and summary.get("summary_version") != POLICY_VERSION:
            summary = _summarize_experiment(runs, cfg)
    item["summary"] = summary or None
    if detail:
        pairs = {p["ai_run_id"]: p["ai_lift_pnl"] for p in summary.get("paired_ai", {}).get("pairs", [])}
        for r in runs:
            r["symbols"] = json.loads(r.pop("symbols_json"))
            r["ai_enabled"] = bool(r["ai_enabled"])
            m = r.pop("metrics")
            for key in ("trim_realized_pnl", "full_exit_realized_pnl", "ai_cost_usd", "ai_spent_usd",
                        "ai_coverage_complete", "gross_pnl",
                        "benchmark", "coverage_errors", "exposure_pct", "turnover_pct", "total_costs"):
                r[key] = m.get(key)
            r["trial"] = m.get("variant")
            r["ai_lift_pnl"] = pairs.get(r["id"])
            r["modeled_options"] = bool(m.get("modeled_options"))
            r["research_only"] = True
        item["runs"] = runs
    return item


def list_experiments(db_path: Path, profile_id: str, *, limit: int = 40) -> list[dict[str, Any]]:
    with _reader(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM sim_experiments WHERE profile_id = ? ORDER BY created_at DESC LIMIT ?",
            (str(profile_id), max(1, min(100, int(limit)))),
        ).fetchall()
        return [_experiment_item(conn, row, detail=False) for row in rows]


def get_experiment(db_path: Path, experiment_id: str) -> dict[str, Any] | None:
    with _reader(db_path) as conn:
        row = conn.execute("SELECT * FROM sim_experiments WHERE id = ?", (experiment_id,)).fetchone()
        return _experiment_item(conn, row, detail=True) if row else None


def get_run_experiment_id(db_path: Path, run_id: str) -> str | None:
    with _reader(db_path) as conn:
        row = conn.execute("SELECT experiment_id FROM sim_runs WHERE id = ?", (run_id,)).fetchone()
    return str(row["experiment_id"]) if row else None


def get_run_detail(db_path: Path, run_id: str, *, limit: int = 500, offset: int = 0) -> dict[str, Any] | None:
    with _reader(db_path) as conn:
        row = conn.execute("SELECT * FROM sim_runs WHERE id = ?", (run_id,)).fetchone()
        if not row:
            return None
        summary_row = conn.execute("SELECT summary_json FROM sim_experiments WHERE id=?",
                                   (row["experiment_id"],)).fetchone()
        summary = json.loads(summary_row[0] or "{}")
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
    metrics = item["metrics"]
    metrics["research_only"] = True
    matches = summary.get("paired_ai", {}).get("pairs", [])
    metrics["ai_lift_pnl"] = next((p["ai_lift_pnl"] for p in matches if p["ai_run_id"] == run_id), None)
    if "coverage_errors" not in metrics:
        metrics["coverage_errors"] = ["Legacy experiment. Corporate actions and matched sessions unverified."]
    extras = metrics.pop("_fills", [])
    for i, t in enumerate(trades, max(0, int(offset))):
        if i < len(extras):
            t.update(extras[i])
        t["is_trim"] = bool(t["is_trim"])
    item["trades"] = trades
    item["trades_total"] = int(total_rows)
    return item
