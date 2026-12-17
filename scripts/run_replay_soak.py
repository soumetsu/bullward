"""Command-line entry point for Bullward's deterministic replay/soak harness (backend/replay_soak.py).

Soak:    python -m scripts.run_replay_soak --seeds 20 --days 5 --horizons scalp,intraday \
             --out .bullward-local/soak/report.json
Replay:  python -m scripts.run_replay_soak --replay gap_down_stop --seed 3 --symbols AAPL --horizons scalp \
             --events .bullward-local/soak/gap_down_stop-3.json

Exits non-zero on any invariant failure (or harness crash). No network, no model calls, paper only.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from backend.replay_soak import (
    DEFAULT_SCENARIOS, HORIZON_INTERVAL, SCENARIO_BUILDERS, UNIVERSE, format_summary, run_scenario, run_soak,
    write_report,
)


def _csv(value: str) -> tuple[str, ...]:
    items = tuple(item.strip() for item in value.split(",") if item.strip())
    if not items:
        raise argparse.ArgumentTypeError("enter at least one comma-separated value")
    return items


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _replay(args) -> int:
    symbol, horizon = args.symbols[0], args.horizons[0]
    result = run_scenario(args.replay, args.seed, symbol=symbol, horizon=horizon)
    print(f"{result.scenario} seed={result.seed} {result.symbol} {result.horizon}: "
          f"{'PASS' if result.passed else 'FAIL'}  digest={result.digest()[:16]}")
    for failure in result.failures:
        print(f"  {failure.name} at {failure.step}: {failure.detail}")
    if result.missing:
        print(f"  coverage gap: scenario behaviour not exercised {list(result.missing)}")
    if args.events:
        args.events.parent.mkdir(parents=True, exist_ok=True)
        args.events.write_text(json.dumps(result.to_dict(), indent=2, sort_keys=True, default=str) + "\n",
                               encoding="utf-8")
        print(f"events: {args.events}")
    return 0 if result.passed else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Run deterministic paper-engine replay and soak checks.")
    parser.add_argument("--seeds", type=_positive, default=20, help="soak seeds (default 20)")
    parser.add_argument("--days", type=_positive, default=5, help="scenario days per seed (default 5)")
    parser.add_argument("--horizons", type=_csv, default=("scalp", "intraday"),
                        help=f"comma list from {','.join(HORIZON_INTERVAL)}")
    parser.add_argument("--symbols", type=_csv, default=UNIVERSE)
    parser.add_argument("--scenarios", type=_csv, default=DEFAULT_SCENARIOS,
                        help=f"comma list from {','.join(SCENARIO_BUILDERS)}")
    parser.add_argument("--out", type=Path, default=Path(".bullward-local/soak/report.json"))
    parser.add_argument("--replay", choices=sorted(SCENARIO_BUILDERS),
                        help="run one scenario (with --seed, the first --symbols and --horizons) and print it")
    parser.add_argument("--seed", type=int, default=0, help="scenario seed for --replay")
    parser.add_argument("--events", type=Path, help="with --replay: write the full event log here")
    parser.add_argument("--quiet", action="store_true", help="no per-run progress lines")
    parser.add_argument("--tmp-dir", type=Path,
                        help="directory for the disposable per-run SQLite ledgers (default .bullward-local/tmp)")
    args = parser.parse_args(argv)
    if args.tmp_dir:
        os.environ["BULLWARD_SOAK_TMP"] = str(args.tmp_dir)
    unknown = (set(args.horizons) - set(HORIZON_INTERVAL)) | (set(args.scenarios) - set(SCENARIO_BUILDERS)) | \
        (set(args.symbols) - set(UNIVERSE))
    if unknown:
        parser.error(f"unknown horizons, scenarios or symbols: {sorted(unknown)}")
    if args.replay:
        return _replay(args)
    report = run_soak(seeds=args.seeds, days=args.days, horizons=args.horizons, symbols=args.symbols,
                      scenarios=args.scenarios,
                      progress=None if args.quiet else (lambda line: print(line, file=sys.stderr, flush=True)))
    write_report(report, args.out)
    print(format_summary(report))
    print(f"report: {args.out}")
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
