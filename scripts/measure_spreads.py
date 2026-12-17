"""Measure real Schwab bid/ask half-spreads to calibrate backtest costs (backend/costs.py "measured" mode).

    python -m scripts.measure_spreads --symbols SPY,QQQ,AAPL,MSFT,NVDA,TSLA --interval 15 --minutes 30

Every ``--interval`` seconds for ``--minutes`` minutes it asks the app's existing Schwab Level 1 quote call
(backend/schwab.py SchwabClient.level_one_quotes, one REST request per round for all symbols) and records each
symbol's half-spread in bp of the mid: (ask - bid) / 2 / mid x 10,000. It samples only inside the regular
session (exchange calendar, early closes included) and stops at the close; ``--allow-closed`` lifts that for
plumbing tests, and the file then says so and backend/costs.py refuses to use it.

Quotes are skipped (and counted by reason) when bid or ask is missing, the market is locked or crossed, the
quote is marked delayed, the quote time is older than ``--max-age`` seconds, or the half-spread is absurd
(> 500 bp). Per symbol it writes the median and p75 half-spread, the median dollar half-spread and mid, and
the bid/ask sizes seen (raw Schwab sizes in shares; see ``size_units_note``). backend/costs.py uses the p75
(conservative) value.

Output: backend/data/spread_calibration.json (git-ignored; ``--out`` to change), written atomically with the
measurement time and sample counts. Read-only market data: no orders, no model calls. Tokens are never read
or printed by this script; the Schwab client handles them and its errors are already sanitized.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import statistics
import sys
from datetime import UTC, datetime
from pathlib import Path

from backend import costs
from backend.timeframes import EASTERN, session_bounds

MAX_HALF_SPREAD_BPS = 500.0
SKIP_REASONS = ("missing", "locked_or_crossed", "delayed", "stale", "absurd")


def _csv(value: str) -> list[str]:
    return [part.strip().upper() for part in value.split(",") if part.strip()]


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def percentile(values: list[float], fraction: float) -> float | None:
    """Linear-interpolated percentile (fraction in [0, 1]) of ``values``; None when empty."""
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    low = math.floor(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def in_regular_session(moment: datetime) -> bool:
    bounds = session_bounds(moment.astimezone(EASTERN).date())
    return bounds is not None and bounds[0] <= moment < bounds[1]


def classify(quote: dict | None, received_ms: int, max_age_ms: int) -> tuple[str | None, dict | None]:
    """(skip reason, None) or (None, sample) for one Level 1 quote."""
    if not isinstance(quote, dict):
        return "missing", None
    bid, ask = quote.get("bid"), quote.get("ask")
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0
               for v in (bid, ask)):
        return "missing", None
    if ask <= bid:
        return "locked_or_crossed", None
    if quote.get("delayed"):
        return "delayed", None
    quote_time = quote.get("quote_time_ms")
    if isinstance(quote_time, (int, float)) and received_ms - quote_time > max_age_ms:
        return "stale", None
    mid = (bid + ask) / 2
    half = (ask - bid) / 2
    bps = half / mid * 10_000
    if bps > MAX_HALF_SPREAD_BPS:
        return "absurd", None
    return None, {"half_bps": bps, "half_usd": half, "mid": mid,
                  "bid_size": quote.get("bid_size"), "ask_size": quote.get("ask_size")}


def summarize(symbol: str, samples: list[dict], skipped: dict) -> dict:
    halves = [item["half_bps"] for item in samples]
    sizes = [item[key] for item in samples for key in ("bid_size", "ask_size")
             if isinstance(item.get(key), (int, float)) and not isinstance(item.get(key), bool)]
    out = {"symbol": symbol, "samples": len(samples), "skipped": dict(skipped),
           "half_spread_bps_median": None, "half_spread_bps_p75": None, "half_spread_bps_mean": None,
           "half_spread_bps_max": None, "half_spread_usd_median": None, "mid_median": None,
           "bid_size_median": None, "ask_size_median": None, "size_min": None, "size_max": None,
           "size_units_note": "No sizes seen."}
    if halves:
        out.update(half_spread_bps_median=round(statistics.median(halves), 4),
                   half_spread_bps_p75=round(percentile(halves, 0.75), 4),
                   half_spread_bps_mean=round(statistics.fmean(halves), 4),
                   half_spread_bps_max=round(max(halves), 4),
                   half_spread_usd_median=round(statistics.median(item["half_usd"] for item in samples), 6),
                   mid_median=round(statistics.median(item["mid"] for item in samples), 4))
    bids = [item["bid_size"] for item in samples if isinstance(item.get("bid_size"), (int, float))]
    asks = [item["ask_size"] for item in samples if isinstance(item.get("ask_size"), (int, float))]
    if bids:
        out["bid_size_median"] = statistics.median(bids)
    if asks:
        out["ask_size_median"] = statistics.median(asks)
    if sizes:
        out["size_min"], out["size_max"] = min(sizes), max(sizes)
        lots = [lot for lot in (100, 40, 10) if all(float(size) % lot == 0 for size in sizes)]
        note = (f"Every size is a multiple of {lots[0]} shares (round lots are 100, 40 or 10 shares by price since "
                "the 2025 round-lot rule)." if lots else "Sizes include odd-lot values.")
        out["size_units_note"] = (note + " Raw Schwab bidSize/askSize, which the Wave 6 live check found to be shares; "
                                  "sizes do not affect the cost model.")
    return out


async def _default_quote_fn():
    from backend import schwab
    client = schwab.get_client()
    state = client.state()
    if state not in ("ok", "expiring"):
        raise SystemExit(f"Schwab is not ready ({state}); log in through the app first. No quotes were requested.")
    return client.level_one_quotes


async def measure(symbols: list[str], *, interval_s: float, minutes: float, allow_closed: bool = False,
                  max_age_ms: int = 30_000, quote_fn=None, now_fn=None, sleep=asyncio.sleep, log=None) -> dict:
    """Sample quotes and return the calibration dict (not written). ``quote_fn(symbols)`` -> {symbol: L1 quote}."""
    now_fn = now_fn or (lambda: datetime.now(UTC))
    log = log or (lambda text: print(text, file=sys.stderr))
    quote_fn = quote_fn or await _default_quote_fn()
    rounds = max(1, int(round(minutes * 60 / interval_s)))
    samples = {symbol: [] for symbol in symbols}
    skipped = {symbol: dict.fromkeys(SKIP_REASONS, 0) for symbol in symbols}
    started = now_fn()
    errors, taken = 0, 0
    for number in range(1, rounds + 1):
        moment = now_fn()
        if not allow_closed and not in_regular_session(moment):
            log(f"Outside the regular session at {_iso(moment)}; stopping after {taken} round(s).")
            break
        try:
            quotes = await quote_fn(symbols)
        except Exception as error:  # noqa: BLE001 - one failed round is counted, never fatal
            errors += 1
            log(f"round {number}/{rounds}: quote request failed ({type(error).__name__}: {error})")
        else:
            taken += 1
            received_ms = int(now_fn().timestamp() * 1000)
            parts = []
            for symbol in symbols:
                reason, sample = classify(quotes.get(symbol), received_ms, max_age_ms)
                if reason:
                    skipped[symbol][reason] += 1
                else:
                    samples[symbol].append(sample)
                    parts.append(f"{symbol} {sample['half_bps']:.2f}")
            log(f"round {number}/{rounds}: " + (", ".join(parts) or "no usable quotes"))
        if number < rounds:
            await sleep(interval_s)
    finished = now_fn()
    return {"measured_at": _iso(finished), "started_at": _iso(started), "source": "schwab_rest_level_one",
            "statistic_used": "half_spread_bps_p75", "interval_seconds": interval_s, "minutes": minutes,
            "rounds_planned": rounds, "rounds_taken": taken, "request_errors": errors,
            "regular_hours_only": not allow_closed, "max_quote_age_ms": max_age_ms,
            "symbols": {symbol: summarize(symbol, samples[symbol], skipped[symbol]) for symbol in symbols}}


def write_calibration(path: Path, data: dict) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(temp, path)
    return path


def parse_args(argv=None):
    parser = argparse.ArgumentParser(prog="python -m scripts.measure_spreads", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--symbols", default="SPY,QQQ,AAPL,MSFT,NVDA,TSLA")
    parser.add_argument("--interval", type=float, default=15.0, help="Seconds between quote rounds (>= 2)")
    parser.add_argument("--minutes", type=float, default=30.0, help="How long to sample (<= 390)")
    parser.add_argument("--max-age", type=float, default=30.0, help="Skip quotes older than this many seconds")
    parser.add_argument("--allow-closed", action="store_true",
                        help="Sample outside regular hours (plumbing tests only; costs.py will not use the file)")
    parser.add_argument("--out", type=Path, default=costs.CALIBRATION_PATH)
    args = parser.parse_args(argv)
    args.symbols = _csv(args.symbols)
    if not args.symbols or len(args.symbols) > 50:
        parser.error("Give between 1 and 50 symbols.")
    if not 2 <= args.interval <= 3600 or not 0 < args.minutes <= 390 or not 1 <= args.max_age <= 3600:
        parser.error("--interval must be 2-3600 s, --minutes 0-390, --max-age 1-3600 s.")
    return args


def main(argv=None, *, quote_fn=None, now_fn=None, sleep=asyncio.sleep) -> int:
    args = parse_args(argv)
    if not args.allow_closed and not in_regular_session((now_fn or (lambda: datetime.now(UTC)))()):
        print("The regular session is closed; run during market hours (or --allow-closed for a plumbing test).",
              file=sys.stderr)
        return 2
    data = asyncio.run(measure(args.symbols, interval_s=args.interval, minutes=args.minutes,
                               allow_closed=args.allow_closed, max_age_ms=int(args.max_age * 1000),
                               quote_fn=quote_fn, now_fn=now_fn, sleep=sleep))
    path = write_calibration(args.out, data)
    for symbol, entry in data["symbols"].items():
        p75 = entry["half_spread_bps_p75"]
        print(f"{symbol:<6} samples {entry['samples']:>4}  median {entry['half_spread_bps_median']} bp  "
              f"p75 {p75} bp  (default table {costs.default_profile(symbol).half_spread_bps:g} bp)")
    print(f"Wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
