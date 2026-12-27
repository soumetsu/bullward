"""Replay the multi-sleeve automation or Guided Investing over cached Schwab daily bars (backend/historical_replay.py).

    python -m scripts.behavioral_replay --mode active --years 5 --symbols-preset multi_sleeve
    python -m scripts.behavioral_replay --mode guided --tier moderate --years 5
    python -m scripts.behavioral_replay --risk conservative balanced aggressive --workers 3 --json

It opens the database read-only, asks no broker, news service or model, and changes nothing. Several ``--risk`` levels or
``--cost-multiplier`` values run as separate scenarios, in parallel with ``--workers``. Exit code 0: finished; 1: the
replay could not run (the reason is printed).
"""

from __future__ import annotations

import argparse
from datetime import date
import json
from pathlib import Path
import sqlite3
import sys

from backend import guided_investing, historical_replay
from backend.observations import DEFAULT_DB_PATH

GUIDED_TIERS = ("conservative", "moderate", "growth", "aggressive")


def parser() -> argparse.ArgumentParser:
    out = argparse.ArgumentParser(prog="python -m scripts.behavioral_replay", description=__doc__.split("\n\n")[0])
    out.add_argument("--mode", choices=("active", "guided"), default="active")
    out.add_argument("--tier", choices=GUIDED_TIERS, default="moderate", help="Guided mode only.")
    out.add_argument("--years", type=float, default=5)
    out.add_argument("--end", type=date.fromisoformat, help="Last session, YYYY-MM-DD. Default: the newest cached bar.")
    out.add_argument("--symbols-preset", choices=historical_replay.SYMBOL_PRESETS, default="multi_sleeve")
    out.add_argument("--risk", choices=historical_replay.RISK_LEVELS, nargs="+", default=["balanced"])
    out.add_argument("--equity", type=float, default=100_000)
    out.add_argument("--costs", choices=historical_replay.COST_MODES, default="default")
    out.add_argument("--cost-multiplier", type=float, nargs="+", default=[1.0], help="Scales spread and slippage.")
    out.add_argument("--news", choices=historical_replay.NEWS_MODES, default="verdicts")
    out.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="Opened read-only.")
    out.add_argument("--workers", type=int, default=1)
    out.add_argument("--json", action="store_true", help="Print the full result, with trades and the equity curve.")
    return out


def _show(value, unit="", digits=2) -> str:
    return "n/a" if value is None else f"{value:,.{digits}f}{unit}"


def _counts(values) -> str:
    return ", ".join(f"{name} {count}" for name, count in sorted(values.items(), key=lambda item: (-item[1], item[0]))) or "none"


def render(result) -> str:
    metrics, period, skips = result["metrics"], result["period"], result["blackout_skips"]
    lines = [
        f"{result['scenario']['name']}: {period['start']} to {period['end']}, {period['sessions']} sessions, "
        f"{len(period['symbols'])} symbols",
    ]
    if period["symbols_without_bars"]:
        lines.append(f"  NO CACHED BARS, left out: {', '.join(period['symbols_without_bars'])}")
    rows = (
        ("Net P&L", f"${_show(metrics['net_pnl'])}"), ("Return", _show(metrics["return_pct"], "%")),
        ("CAGR", _show(metrics["cagr_pct"], "%")), ("Cost drag (of gross P&L)", _show(metrics["cost_drag_pct"], "%")),
        ("Max drawdown", _show(metrics["max_drawdown_pct"], "%")),
        ("Daily Sharpe / Sortino", f"{_show(metrics['daily_sharpe'])} / {_show(metrics['daily_sortino'])}"),
        ("Profit factor", _show(metrics["profit_factor"])), ("Expectancy", _show(metrics["expectancy_r"], " R", 3)),
        ("Closed trades", str(metrics["closed_trades"])), ("Turnover", _show(metrics["turnover"], "x")),
        ("Average in defensive fund", _show(metrics["average_defensive_pct"], "%")),
        ("Stop-risk peak / cap", f"{_show(metrics['stop_risk_peak_pct'], '%')} / {_show(metrics['stop_risk_cap_pct'], '%')}"),
        ("Sessions over the cap", str(metrics["days_over_stop_risk_cap"])),
        ("Blackout skips", f"{skips['total']} (FOMC {skips['fomc']}, earnings {skips['earnings']}); "
                           f"calendar unavailable {skips['calendar_unavailable']}"),
        ("Exits", _counts(result["exit_reasons"])), ("Other counts", _counts(result["counts"])),
    )
    lines += [f"  {name:<28}{value}" for name, value in rows]
    for label, regime in result["regimes"].items():
        lines.append(f"  {label:<28}{regime['sessions']} sessions ({_show(regime['sessions_pct'], '%', 1)}), "
                     f"return {_show(regime['return_pct'], '%')}, defensive {_show(regime['average_defensive_pct'], '%', 1)}")
    if result["open_at_end"]:
        lines.append("  Still open, valued at the last close: "
                     + ", ".join(f"{held['symbol']} {held['quantity']} ({held['last_bar']})" for held in result["open_at_end"]))
    return "\n".join(lines)


def render_guided(result) -> str:
    metrics, period = result["metrics"], result["period"]
    lines = [
        f"{result['scenario']['name']}: {period['start']} to {period['end']}, {period['sessions']} sessions, "
        f"tier {result['scenario']['tier']} ({', '.join(period['symbols'])})",
    ]
    if period["symbols_without_bars"]:
        lines.append(f"  NO CACHED BARS, left out: {', '.join(period['symbols_without_bars'])}")
    rows = (
        ("Net P&L", f"${_show(metrics['net_pnl'])}"), ("Return", _show(metrics["return_pct"], "%")),
        ("CAGR", _show(metrics["cagr_pct"], "%")), ("Cost drag (of gross P&L)", _show(metrics["cost_drag_pct"], "%")),
        ("Max drawdown", _show(metrics["max_drawdown_pct"], "%")),
        ("Daily Sharpe / Sortino", f"{_show(metrics['daily_sharpe'])} / {_show(metrics['daily_sortino'])}"),
        ("Turnover", _show(metrics["turnover"], "x")),
        ("Rebalances / trades", f"{metrics['rebalances']} / {metrics['total_trades']}"),
        ("Triggers", _counts(result["rebalance_triggers"])),
        ("Ending cash", f"${_show(result['ending_cash'])}"),
    )
    lines += [f"  {name:<28}{value}" for name, value in rows]
    if result["ending_holdings"]:
        lines.append("  Ending holdings: "
                     + ", ".join(f"{sym} {qty}" for sym, qty in sorted(result["ending_holdings"].items())))
    return "\n".join(lines)


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    if args.mode == "guided":
        try:
            data = historical_replay.load_data(args.db, guided_investing.GUIDED_SYMBOLS,
                                               years=args.years, end=args.end)
            results = [
                historical_replay.run_guided_replay(
                    data, tier=args.tier, starting_equity=args.equity,
                    cost_mode=args.costs, cost_multiplier=multiplier,
                )
                for multiplier in dict.fromkeys(args.cost_multiplier)
            ]
        except (ValueError, sqlite3.Error) as error:
            print(f"The replay could not run: {error}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps({"mode": "guided", "tier": args.tier, "status": "finished",
                              "disclaimer": historical_replay.DISCLAIMER, "results": results}, allow_nan=False))
            return 0
        print("\n\n".join(map(render_guided, results)))
        print("\nLimits of this replay:\n" + "\n".join(f"  - {text}" for text in historical_replay.LIMITATIONS))
        print("\n" + historical_replay.DISCLAIMER)
        return 0
    try:
        scenarios = [historical_replay.Scenario(
            name=risk if len(args.cost_multiplier) == 1 else f"{risk}, costs x{multiplier:g}", risk=risk,
            starting_equity=args.equity, cost_mode=args.costs, cost_multiplier=multiplier, news=args.news)
            for risk in dict.fromkeys(args.risk) for multiplier in dict.fromkeys(args.cost_multiplier)]
        data = historical_replay.load_data(args.db, historical_replay.preset_symbols(args.symbols_preset),
                                           years=args.years, end=args.end)
        results = historical_replay.run_scenarios(data, scenarios, workers=args.workers)
    except (ValueError, sqlite3.Error) as error:           # ReplayError is a ValueError
        print(f"The replay could not run: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"mode": "active", "status": "finished", "disclaimer": historical_replay.DISCLAIMER,
                          "results": results}, allow_nan=False))
        return 0
    print("\n\n".join(map(render, results)))
    print("\nLimits of this replay:\n" + "\n".join(f"  - {text}" for text in historical_replay.LIMITATIONS))
    print("\n" + historical_replay.DISCLAIMER)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
