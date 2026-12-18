"""Read-only Webull stream smoke check for AAPL and SPY."""

import argparse
import asyncio
import json
from statistics import median
import time

from backend.webull_stream import WebullStreamError, make_transport


SYMBOLS = ("AAPL", "SPY")
L1_FIELDS = ("bid", "ask", "bid_size", "ask_size", "last", "quote_time_ms", "recv_ts_ms")


def _metric(values):
    return round(median(values), 3) if values else None


async def check(seconds: float) -> dict:
    try:
        transport = make_transport()
    except WebullStreamError as error:
        return {"status": "rejected", "reason": str(error)}
    if transport is None:
        return {"status": "unavailable", "reason": "Webull stream is unconfigured or SDK unavailable."}
    arrivals = {symbol: [] for symbol in SYMBOLS}
    latencies = {symbol: [] for symbol in SYMBOLS}
    complete = dict.fromkeys(SYMBOLS, 0)
    subscribed = False
    deadline = time.monotonic() + seconds
    try:
        await transport.connect()
        await transport.subscribe(SYMBOLS)
        subscribed = True
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            try:
                message = await transport.receive(min(2.0, max(0.001, remaining)))
            except TimeoutError:
                continue
            symbol = message.get("symbol")
            if symbol not in arrivals:
                continue
            arrivals[symbol].append(message["recv_ts_ms"])
            latencies[symbol].append(message["recv_ts_ms"] - message["quote_time_ms"])
            complete[symbol] += int(all(message.get(field) is not None for field in L1_FIELDS))
    except WebullStreamError as error:
        return {"status": "rejected", "reason": str(error)}
    except Exception:
        return {"status": "error", "reason": "Unexpected sanitized stream-check failure."}
    finally:
        if subscribed:
            try:
                await transport.unsubscribe(SYMBOLS)
            except Exception:
                pass
        await transport.disconnect()

    symbols = {}
    for symbol, stamps in arrivals.items():
        intervals = [later - earlier for earlier, later in zip(stamps, stamps[1:])]
        count = len(stamps)
        symbols[symbol] = {
            "messages": count,
            "first_interarrival_ms": intervals[0] if intervals else None,
            "median_interarrival_ms": _metric(intervals),
            "median_latency_ms": _metric(latencies[symbol]),
            "l1_complete": f"{complete[symbol]}/{count}",
        }
    return {"status": "ok" if all(arrivals.values()) else "no_data", "seconds": seconds, "symbols": symbols}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=30.0)
    args = parser.parse_args()
    if not 1 <= args.seconds <= 45:
        parser.error("--seconds must be between 1 and 45")
    print(json.dumps(asyncio.run(check(args.seconds)), sort_keys=True))


if __name__ == "__main__":
    main()
