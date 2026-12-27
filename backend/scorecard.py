"""Strategy scorecard and the user-adjustable pass bar (Wave 7 shared contract).

A scorecard summarizes ONE (symbol, horizon, interval, strategy) walk-forward result from its
OUT-OF-SAMPLE trades and equity curve only. The pass bar (GateConfig) is applied as explicit
checks, each with a value, a threshold, an ok flag and a plain-language label:

    net_positive_after_tax  OOS net P&L after the flat tax > 0            (strict)
    profit_factor           OOS gross wins / gross losses >= min_profit_factor
    max_drawdown            OOS max drawdown % <= max_drawdown_pct
    min_trades              OOS trade count >= min_trades
    walk_forward_folds      positive OOS folds / folds > min_positive_fold_fraction (strictly more)

``passed`` is True only when every check is ok. A scorecard also records the ``cost_profile`` (half-spread
and slippage bps, source, measurement time; see backend/costs.py) its backtest charged and, from the sweep,
``data_depth`` (how much history the result rests on), so a reader can tell which costs and how much data
produced every number.

Benchmark context (information only; NOT part of the pass bar, the checks, the ranking or the haircut):
``benchmark`` compares the rule with simply holding the symbol over EXACTLY the same out-of-sample bars and
starting equity (see ``buy_hold_benchmark``). A rule can pass the bar and still trail buy-and-hold by a wide
margin; the scorecard says so plainly. An optional ``beats_buy_hold`` gate could be added later as an owner
setting; it is not one today. The defaults are fixed in DEFAULT_GATE; user
overrides go through ``merge_gate`` which validates and bounds every field. Never loosen the bar to
make results look better; a result table where nothing passes is a valid, honest answer.
"""

from __future__ import annotations

import bisect
import math
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime

from .backtest import (DEFAULT_CASH_ANNUAL_RATE, DEFAULT_LTCG_SCENARIO_RATE, cash_benchmark, daily_ratio_metrics,
                       max_drawdown, periods_per_year, ratio_metrics, tax_scenarios)
from .tax import DEFAULT_TAX_RATE, after_tax, validate_rate
from .timeframes import EASTERN

CHECK_NAMES = ("net_positive_after_tax", "profit_factor", "max_drawdown", "min_trades", "walk_forward_folds")

# field -> (kind, low, high). Bounds keep the bar meaningful (no profit factor below 1, etc.).
GATE_BOUNDS = {
    "min_profit_factor": ("float", 1.0, 10.0),
    "max_drawdown_pct": ("float", 0.5, 50.0),
    "min_trades": ("int", 10, 100_000),
    "min_positive_fold_fraction": ("float", 0.0, 0.95),
    "require_net_after_tax_positive": ("bool", None, None),
}


def _coerce(name: str, value):
    kind, low, high = GATE_BOUNDS[name]
    if kind == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{name} must be true or false.")
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a number.")
    if kind == "int":
        if float(value) != int(value):
            raise ValueError(f"{name} must be a whole number.")
        value = int(value)
    else:
        value = float(value)
    if not low <= value <= high:
        raise ValueError(f"{name} must be between {low:g} and {high:g}.")
    return value


@dataclass(frozen=True)
class GateConfig:
    min_profit_factor: float = 1.3
    max_drawdown_pct: float = 10.0
    min_trades: int = 100
    min_positive_fold_fraction: float = 0.5   # strictly more than this fraction of folds must be positive
    require_net_after_tax_positive: bool = True

    def __post_init__(self):
        for name in GATE_BOUNDS:
            object.__setattr__(self, name, _coerce(name, getattr(self, name)))

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict | None) -> "GateConfig":
        return merge_gate(data, DEFAULT_GATE)

    def validated(self) -> "GateConfig":
        return self


DEFAULT_GATE = GateConfig()


def merge_gate(overrides: dict | None, base: GateConfig = DEFAULT_GATE) -> GateConfig:
    """Return ``base`` with validated ``overrides`` applied. Unknown keys or out-of-bounds values raise
    ValueError (nothing is silently clamped, so a user always sees the bar actually used)."""
    if overrides is None:
        return base
    if not isinstance(overrides, dict):
        raise ValueError("Gate overrides must be an object.")
    known = {item.name for item in fields(GateConfig)}
    unknown = sorted(set(overrides) - known)
    if unknown:
        raise ValueError(f"Unknown gate field(s): {', '.join(unknown)}.")
    clean = {name: _coerce(name, value) for name, value in overrides.items() if value is not None}
    return replace(base, **clean)


def gate_payload(gate: GateConfig = DEFAULT_GATE, tax_rate: float = DEFAULT_TAX_RATE) -> dict:
    """Shape used by GET /api/strategy-gate."""
    return {"pass_bar": gate.to_dict(), "tax_rate": validate_rate(tax_rate), "defaults": DEFAULT_GATE.to_dict(),
            "bounds": {name: {"type": kind, "min": low, "max": high} for name, (kind, low, high) in GATE_BOUNDS.items()}}


# --------------------------------------------------------------------------- metrics

def _mean(values):
    return sum(values) / len(values) if values else None


def oos_metrics(trades: list[dict], equities: list[float], *, starting_equity: float, interval_minutes: int,
                total_costs: float, tax_rate: float, fold_net: list[float], trials: int) -> dict:
    """Scorecard metrics from out-of-sample trades and the OOS equity curve (first point = start)."""
    pnls = [float(trade["net_pnl"]) for trade in trades]
    taxed = after_tax(pnls, tax_rate)
    gross = math.fsum(float(trade["gross_pnl"]) for trade in trades)
    wins = [value for value in pnls if value > 0]
    losses = [value for value in pnls if value < 0]
    r_values = [trade["r_multiple"] for trade in trades if trade.get("r_multiple") is not None]
    _, drawdown_pct = max_drawdown(equities)
    if not math.isfinite(drawdown_pct):
        drawdown_pct = None
    sharpe, sortino = ratio_metrics(equities, periods_per_year(interval_minutes)) if len(equities) > 2 else (None, None)
    return {
        "net_pnl": taxed["net"],
        "net_pnl_after_tax": taxed["after_tax"],
        "tax": taxed["tax"],
        "return_pct": taxed["net"] / starting_equity * 100 if starting_equity else None,
        "profit_factor": sum(wins) / -sum(losses) if losses else None,
        "max_drawdown_pct": drawdown_pct,
        "trades": len(trades),
        "win_rate": len(wins) / len(trades) * 100 if trades else None,
        "expectancy_r": _mean(r_values),
        "sharpe": sharpe,
        "sortino": sortino,
        # Costs (spread, slippage, delay, commissions, fees) as a share of |gross P&L before costs|.
        "cost_drag_pct": total_costs / abs(gross) * 100 if gross else None,
        "folds_total": len(fold_net),
        "folds_positive": sum(1 for value in fold_net if value > 0),
        "trials": int(trials),
    }


def _fmt(value, digits=2):
    return "n/a" if value is None else f"{value:,.{digits}f}"


def evaluate_checks(metrics: dict, gate: GateConfig) -> list[dict]:
    """The five pass-bar checks with explicit ok flags and human labels."""
    checks = []
    after = metrics["net_pnl_after_tax"]
    checks.append({
        "name": "net_positive_after_tax",
        "label": (f"Out-of-sample net P&L after tax is ${_fmt(after)}; it must be above $0."
                  if gate.require_net_after_tax_positive else
                  f"Out-of-sample net P&L after tax is ${_fmt(after)} (not required by this pass bar)."),
        "value": after, "threshold": 0.0,
        "ok": (after > 0) if gate.require_net_after_tax_positive else True,
    })
    pf = metrics["profit_factor"]
    trades = metrics["trades"]
    # No losing trade: profit factor is undefined (infinite). It passes only with at least one win.
    pf_ok = pf >= gate.min_profit_factor if pf is not None else (trades > 0 and metrics["net_pnl"] > 0)
    checks.append({
        "name": "profit_factor",
        "label": (f"Profit factor is {_fmt(pf)}; it must be at least {gate.min_profit_factor:g}." if pf is not None
                  else f"Profit factor is undefined (no losing trades); it must be at least {gate.min_profit_factor:g}."),
        "value": pf, "threshold": gate.min_profit_factor, "ok": bool(pf_ok),
    })
    dd = metrics["max_drawdown_pct"]
    checks.append({
        "name": "max_drawdown",
        "label": f"Maximum drawdown is {_fmt(dd)}%; it must be at most {gate.max_drawdown_pct:g}%.",
        "value": dd, "threshold": gate.max_drawdown_pct,
        "ok": dd is not None and math.isfinite(dd) and dd <= gate.max_drawdown_pct,
    })
    checks.append({
        "name": "min_trades",
        "label": f"{trades} out-of-sample trades; at least {gate.min_trades} are required.",
        "value": trades, "threshold": gate.min_trades, "ok": trades >= gate.min_trades,
    })
    total, positive = metrics["folds_total"], metrics["folds_positive"]
    fraction = positive / total if total else 0.0
    checks.append({
        "name": "walk_forward_folds",
        "label": (f"{positive} of {total} walk-forward test folds were profitable; more than "
                  f"{gate.min_positive_fold_fraction:.0%} are required."),
        "value": fraction, "threshold": gate.min_positive_fold_fraction,
        "ok": total > 0 and fraction > gate.min_positive_fold_fraction,
    })
    return checks


# --------------------------------------------------------------------------- buy-and-hold benchmark

SHORT_WINDOW_HORIZONS = ("scalp", "intraday")


def _after_tax(net: float, tax_rate: float) -> float:
    return net * (1 - tax_rate) if net > 0 else net


def _signed_pct(value: float | None, digits: int = 1) -> str:
    return "n/a" if value is None else f"{value:+,.{digits}f}%"


def time_in_market(oos_bars: list[dict], trades: list[dict]) -> tuple[int, float | None]:
    """(bars in the market, percent of OOS bars). A bar counts when a position was open at any point during it,
    entry and exit bars included (conservative: it slightly overstates exposure)."""
    stamps = [bar["timestamp"] for bar in oos_bars]
    held: set[int] = set()
    for trade in trades:
        entry, exit_ = trade.get("entry_time"), trade.get("exit_time")
        if not entry or not exit_:
            continue
        held.update(range(bisect.bisect_left(stamps, entry), bisect.bisect_right(stamps, exit_)))
    return len(held), (len(held) / len(stamps) * 100 if stamps else None)


def buy_hold_core(oos_bars: list[dict], starting_equity: float, cost_profile: dict | None) -> dict | None:
    """Pre-tax buy-and-hold over ``oos_bars``: fully invested (fractional shares) at the first bar's open plus
    one half-spread and one slippage, marked at each close, sold at the last bar's close minus one half-spread
    and one slippage. Half-spread = max(min_half_spread, price x half_spread_bps); slippage = price x
    slippage_bps (backend/costs.py profile; the flat 1+1 bp profile when none is given). No commissions, fees or
    latency are charged (all are negligible for one round trip)."""
    if not oos_bars or starting_equity <= 0:
        return None
    profile = cost_profile or {"half_spread_bps": 1.0, "slippage_bps": 1.0, "min_half_spread": 0.005}

    def cost(price):
        half = max(float(profile.get("min_half_spread", 0.005)), price * float(profile["half_spread_bps"]) / 10_000)
        return half + price * float(profile["slippage_bps"]) / 10_000

    entry_ref, exit_ref = float(oos_bars[0]["open"]), float(oos_bars[-1]["close"])
    if entry_ref <= 0 or exit_ref <= 0:
        return None
    entry_fill, exit_fill = entry_ref + cost(entry_ref), exit_ref - cost(exit_ref)
    shares = starting_equity / entry_fill
    equities = [starting_equity] + [shares * float(bar["close"]) for bar in oos_bars[:-1]] + [shares * exit_fill]
    _, drawdown = max_drawdown(equities)
    net = shares * exit_fill - starting_equity
    return {"entry_price": round(entry_ref, 6), "entry_fill": round(entry_fill, 6), "exit_price": round(exit_ref, 6),
            "exit_fill": round(exit_fill, 6), "buy_hold_net_pnl": net,
            "buy_hold_return_pct": net / starting_equity * 100,
            "buy_hold_max_drawdown_pct": drawdown if math.isfinite(drawdown) else None,
            "round_trip_cost": round(shares * (cost(entry_ref) + cost(exit_ref)), 6)}


def finalize_benchmark(core: dict, *, symbol: str, horizon: str, strategy_net_after_tax: float,
                       starting_equity: float, tax_rate: float, ltcg_tax_rate: float | None = None) -> dict:
    """Add the after-tax and comparison fields (recomputed on read when the owner changes the tax rate)."""
    tax_rate = validate_rate(tax_rate)
    out = dict(core)
    if ltcg_tax_rate is None:
        ltcg_tax_rate = (out.get("tax_scenarios") or {}).get("ltcg", {}).get("rate", DEFAULT_LTCG_SCENARIO_RATE)
    out["tax_scenarios"] = tax_scenarios(out["buy_hold_net_pnl"], tax_rate, ltcg_tax_rate)
    out["tax_rate"] = tax_rate
    out["buy_hold_after_tax_return_pct"] = _after_tax(out["buy_hold_net_pnl"], tax_rate) / starting_equity * 100
    strategy = strategy_net_after_tax / starting_equity * 100 if starting_equity else None
    out["strategy_return_pct"] = strategy
    exposure = out.get("time_in_market_pct")
    out["return_per_exposure_pct"] = strategy / (exposure / 100) if strategy is not None and exposure else None
    out["beats_buy_hold"] = bool(strategy is not None and strategy > out["buy_hold_after_tax_return_pct"])
    window = ""
    if out.get("short_window"):
        window = (f" This is a short window of {out.get('oos_sessions')} sessions, so the comparison says little "
                  "about the long run.")
    in_market = "n/a" if exposure is None else f"{exposure:.0f}%"
    out["summary"] = (f"Holding {symbol} over the same period returned {_signed_pct(out['buy_hold_after_tax_return_pct'])} "
                      f"after tax; this rule returned {_signed_pct(strategy)} after tax, in the market {in_market} of "
                      f"the time ({'beats' if out['beats_buy_hold'] else 'trails'} buy-and-hold).{window}")
    return out


def buy_hold_benchmark(*, symbol: str, horizon: str, oos_bars: list[dict], oos_trades: list[dict],
                       starting_equity: float, cost_profile: dict | None, strategy_net_after_tax: float,
                       tax_rate: float = DEFAULT_TAX_RATE, ltcg_tax_rate: float = DEFAULT_LTCG_SCENARIO_RATE) -> dict | None:
    """The ``benchmark`` block for a scorecard: buy-and-hold over exactly ``oos_bars`` (the concatenated OOS test
    bars, oldest first) versus the rule's after-tax return and time in market. Information only."""
    core = buy_hold_core(oos_bars, starting_equity, cost_profile)
    if core is None:
        return None
    bars_in, exposure = time_in_market(oos_bars, oos_trades)
    sessions = len({_session_day(bar["timestamp"]) for bar in oos_bars})
    core.update(start=oos_bars[0]["timestamp"], end=oos_bars[-1]["timestamp"], oos_bars=len(oos_bars),
                oos_sessions=sessions, bars_in_market=bars_in, time_in_market_pct=exposure,
                short_window=horizon in SHORT_WINDOW_HORIZONS, starting_equity=starting_equity,
                definition=("Fully invested at the first out-of-sample open and sold at the last out-of-sample "
                            "close, one spread plus slippage each side from the same cost profile, the scorecard's "
                            "flat tax on a gain only (no credit for a loss); information only, not part of the pass "
                            "bar."))
    return finalize_benchmark(core, symbol=symbol, horizon=horizon, strategy_net_after_tax=strategy_net_after_tax,
                              starting_equity=starting_equity, tax_rate=tax_rate, ltcg_tax_rate=ltcg_tax_rate)


def _session_day(timestamp: str):
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(EASTERN).date()


def build_scorecard(*, symbol: str, horizon: str, strategy: str, params: dict | None, exit_profile: dict | None,
                    interval: str, interval_minutes: int, oos_trades: list[dict], oos_equities: list[float],
                    starting_equity: float, total_costs: float, fold_net: list[float], trials: int,
                    period: dict, gate: GateConfig | dict | None = None, tax_rate: float = DEFAULT_TAX_RATE,
                    notes: list[str] | None = None, cost_profile: dict | None = None,
                    data_depth: dict | None = None, benchmark: dict | None = None,
                    oos_daily_equities: list[float] | None = None, cash_annual_rate: float = DEFAULT_CASH_ANNUAL_RATE,
                    ltcg_tax_rate: float = DEFAULT_LTCG_SCENARIO_RATE) -> dict:
    """Exactly the shared-contract Scorecard dict (metrics from out-of-sample data only)."""
    gate = merge_gate(gate) if isinstance(gate, dict) else (gate or DEFAULT_GATE).validated()
    tax_rate = validate_rate(tax_rate)
    metrics = oos_metrics(oos_trades, oos_equities, starting_equity=starting_equity,
                          interval_minutes=interval_minutes, total_costs=total_costs, tax_rate=tax_rate,
                          fold_net=fold_net, trials=trials)
    if oos_daily_equities is None:
        oos_daily_equities = oos_equities[1:] if interval == "1d" else []
    metrics.update(daily_ratio_metrics(oos_daily_equities, starting_equity, cash_annual_rate=cash_annual_rate))
    metrics["tax_scenarios"] = tax_scenarios(metrics["net_pnl"], tax_rate, ltcg_tax_rate)
    checks = evaluate_checks(metrics, gate)
    passed = all(check["ok"] for check in checks)
    notes = list(notes or [])
    if not passed:
        failed = [check["name"] for check in checks if not check["ok"]]
        notes.append("Did not pass the bar: " + ", ".join(failed) + ".")
    return {
        "symbol": symbol, "horizon": horizon, "strategy": strategy, "params": params or {},
        "exit_profile": exit_profile, "interval": interval, "passed": passed, "checks": checks,
        "metrics": metrics, "gate": gate.to_dict(), "tax_rate": tax_rate,
        "period": {"start": period.get("start"), "end": period.get("end")}, "notes": notes,
        "cost_profile": dict(cost_profile) if cost_profile else None,
        "data_depth": dict(data_depth) if data_depth else None,
        "benchmark": dict(benchmark) if benchmark else None,
        "cash_benchmark": cash_benchmark(starting_equity, metrics["net_pnl"], period.get("start"), period.get("end"),
                                         annual_rate=cash_annual_rate, ordinary_rate=tax_rate),
    }
