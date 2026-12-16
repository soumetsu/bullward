"""Run the Wave 7 walk-forward strategy sweep and write an honest results table.

    python -m scripts.run_sweep --symbols SPY,QQQ --horizons scalp,intraday,swing \
        --out .bullward-local/sweeps/<name>.json

Bars come from the local history cache (backend/history.py tables) only. Nothing is downloaded
unless --fetch is passed, which fills cache gaps from Schwab first and Massive as fallback (real
network calls; announce them to the owner first). No model is called. Paper research only.

The JSON output holds every scorecard (passing or not), per-fold details, the multiple-testing
haircut and a summary whose ``none_pass`` flag and message say plainly when nothing passed.
A checkpoint next to --out makes an interrupted run resumable per (symbol, horizon).
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
import sys

from backend import sweep
from backend.horizons import HORIZONS, UNIVERSE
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
    overrides = {name: getattr(args, name) for name in GATE_FLAGS if getattr(args, name) is not None}
    try:
        args.gate = merge_gate(overrides)
    except ValueError as error:
        parser.error(str(error))
    return args


async def run(args) -> dict:
    end = None
    if args.end:
        from backend.timeframes import EASTERN
        end = datetime.combine(datetime.strptime(args.end, "%Y-%m-%d").date(), datetime.min.time(), EASTERN)
    checkpoint = args.out.with_suffix(".checkpoint.json")
    if args.no_resume and checkpoint.exists():
        checkpoint.unlink()
    return await sweep.run_sweep_async(
        args.symbols, args.horizons, db_path=args.db, fetch=args.fetch, intervals=args.interval_map, end=end,
        gate=args.gate, tax_rate=args.tax_rate, starting_equity=args.starting_equity,
        allow_short=args.allow_short, max_exit_profiles=args.max_exit_profiles, checkpoint=checkpoint,
        progress=lambda unit, results: print(f"done {unit}: {len(results)} result(s)", file=sys.stderr))


def main(argv=None) -> int:
    args = parse_args(argv)
    result = asyncio.run(run(args))
    result["cli"] = {"fetch": args.fetch, "ran_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    print(sweep.results_table(result))
    empty = [key for key, load in result["loads"].items() if not load.get("bars")]
    if empty:
        print(f"\nNo cached bars for: {', '.join(empty)}" + ("" if args.fetch else " (run with --fetch to download)."))
    print(f"\nWrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
