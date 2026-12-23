"""Run the Wave 7 walk-forward strategy sweep and write an honest results table.

    python -m scripts.run_sweep --symbols SPY,QQQ --horizons scalp,intraday,swing \
        --out .bullward-local/sweeps/<name>.json

Bars come from the local history cache (backend/history.py tables) only. Nothing is downloaded
unless --fetch is passed, which fills cache gaps from Schwab (real network calls; announce them to
the owner first). Price history is Schwab only; Massive serves news, never prices. No model is
called. Paper research only.

Costs: --cost-profile measured (the default since Prompt 87), default (the declared per-symbol table in
backend/costs.py), flat (the earlier
1.0 bp half-spread + 1.0 bp slippage for every symbol, for before/after comparisons) or measured
(p75 spreads from scripts/measure_spreads.py; falls back to the table when missing or stale). The
choice is fixed before any result is computed and recorded in every scorecard.

--lookback-days overrides the calendar-day window (e.g. --lookback-days 1d=5500 or a bare number
for every selected interval). A window longer than Schwab keeps for that interval is rejected.

The JSON output holds every scorecard (passing or not), per-fold details, the multiple-testing
haircut and a summary whose ``none_pass`` flag and message say plainly when nothing passed.
A checkpoint next to --out (one per cost profile, e.g. <out>.default.checkpoint.json) makes an
interrupted run resumable per (symbol, horizon); flat and calibrated runs never share one.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
import sys

from backend import costs, sweep
from backend.horizons import HORIZONS, UNIVERSE, validate_lookback
from backend.scorecard import merge_gate
from backend.tax import DEFAULT_TAX_RATE

GATE_FLAGS = ("min_profit_factor", "max_drawdown_pct", "min_trades", "min_positive_fold_fraction")


def _csv(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def parse_args(argv=None):
    parser = argparse.ArgumentParser(prog="python -m scripts.run_sweep", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--symbols", default=",".join(UNIVERSE), help="Comma-separated symbols")
    parser.add_argument("--horizons", default=",".join(HORIZONS), help="Comma-separated: scalp,intraday,swing")
    parser.add_argument("--intervals", default="", help="Optional subset, e.g. 5m,1h,1d (default: every horizon interval)")
    parser.add_argument("--out", type=Path, required=True, help="Output JSON path (keep it under .bullward-local/)")
    parser.add_argument("--db", type=Path, default=None, help="SQLite path (default: INVEST_OBSERVATIONS_DB or the app DB)")
    parser.add_argument("--fetch", action="store_true", help="Allow network downloads to fill cache gaps")
    parser.add_argument("--end", default=None, help="Window end date YYYY-MM-DD (default: today, completed sessions)")
    parser.add_argument("--tax-rate", type=float, default=DEFAULT_TAX_RATE)
    parser.add_argument("--starting-equity", type=float, default=10_000.0)
    parser.add_argument("--allow-short", action="store_true")
    parser.add_argument("--max-exit-profiles", type=int, default=sweep.MAX_EXIT_PROFILES)
    parser.add_argument("--no-resume", action="store_true", help="Ignore an existing checkpoint")
    parser.add_argument("--cost-profile", default="measured", choices=costs.MODES,
                        help="Per-symbol cost assumptions: default table, flat 1+1 bp, or measured spreads")
    parser.add_argument("--lookback-days", default="",
                        help="Calendar-day window: a number for every interval, or 1d=5500,5m=255")
    for name in GATE_FLAGS:
        parser.add_argument("--" + name.replace("_", "-"), type=float, default=None,
                            help=f"Pass bar override (default {getattr(merge_gate(None), name)})")
    args = parser.parse_args(argv)
    args.symbols = [s.upper() for s in _csv(args.symbols)]
    args.horizons = [h.lower() for h in _csv(args.horizons)]
    unknown = [h for h in args.horizons if h not in HORIZONS]
    if unknown or not args.symbols or not args.horizons:
        parser.error(f"Unknown horizon(s) {unknown}; choose from {', '.join(HORIZONS)}." if unknown
                     else "Give at least one symbol and one horizon.")
    wanted = set(_csv(args.intervals))
    args.interval_map = None
    if wanted:
        args.interval_map = {h: tuple(i for i in HORIZONS[h].intervals if i in wanted) for h in args.horizons}
        empty = [h for h, items in args.interval_map.items() if not items]
        if empty:
            parser.error(f"--intervals leaves nothing to run for {', '.join(empty)}.")
    selected = {i for h in args.horizons for i in (args.interval_map or {}).get(h, HORIZONS[h].intervals)}
    try:
        args.lookback_map = parse_lookback(args.lookback_days, selected)
    except ValueError as error:
        parser.error(str(error))
    overrides = {name: getattr(args, name) for name in GATE_FLAGS if getattr(args, name) is not None}
    try:
        args.gate = merge_gate(overrides)
    except ValueError as error:
        parser.error(str(error))
    return args


def parse_lookback(text: str, intervals) -> dict | None:
    """'5500' -> every selected interval; '1d=5500,5m=255' -> per interval. Each value must fit Schwab's depth."""
    text = (text or "").strip()
    if not text:
        return None
    out = {}
    for part in _csv(text):
        interval, _, value = part.rpartition("=")
        targets = [interval] if interval else sorted(intervals)
        if interval and interval not in intervals:
            raise ValueError(f"--lookback-days names {interval}, which is not a selected interval.")
        try:
            days = int(value)
        except ValueError:
            raise ValueError(f"--lookback-days value {value!r} is not a whole number of days.") from None
        for target in targets:
            out[target] = validate_lookback(target, days)
    return out


def checkpoint_path(out: Path, cost_mode: str) -> Path:
    return out.with_suffix(f".{cost_mode}.checkpoint.json")


async def run(args) -> dict:
    end = None
    if args.end:
        from backend.timeframes import EASTERN
        end = datetime.combine(datetime.strptime(args.end, "%Y-%m-%d").date(), datetime.min.time(), EASTERN)
    checkpoint = checkpoint_path(args.out, args.cost_profile)
    if args.no_resume and checkpoint.exists():
        checkpoint.unlink()
    return await sweep.run_sweep_async(
        args.symbols, args.horizons, db_path=args.db, fetch=args.fetch, intervals=args.interval_map, end=end,
        lookback_days=args.lookback_map, cost_mode=args.cost_profile,
        gate=args.gate, tax_rate=args.tax_rate, starting_equity=args.starting_equity,
        allow_short=args.allow_short, max_exit_profiles=args.max_exit_profiles, checkpoint=checkpoint,
        progress=lambda unit, results: print(f"done {unit}: {len(results)} result(s)", file=sys.stderr))


def main(argv=None) -> int:
    args = parse_args(argv)
    result = asyncio.run(run(args))
    result["cli"] = {"fetch": args.fetch, "cost_profile": args.cost_profile, "lookback_days": args.lookback_map,
                     "ran_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    print(sweep.results_table(result))
    shallow = [key for key, load in result["loads"].items() if load.get("depth_limited")]
    if shallow:
        print(f"\nData depth: bars start later than requested for {', '.join(shallow)} (see loads[*].message).")
    empty = [key for key, load in result["loads"].items() if not load.get("bars")]
    if empty:
        print(f"\nNo cached bars for: {', '.join(empty)}" + ("" if args.fetch else " (run with --fetch to download)."))
    print(f"\nWrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
