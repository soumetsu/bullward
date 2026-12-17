"""scripts/measure_spreads.py with a fake Schwab quote function and a fake clock: no network, no token."""
import asyncio
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from backend import costs
from scripts import measure_spreads as ms

OPEN_DAY = datetime(2026, 12, 15, 15, 0, tzinfo=UTC)      # Tuesday 10:00 ET, regular session
SATURDAY = datetime(2026, 12, 19, 15, 0, tzinfo=UTC)


class Clock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)


def quote(bid, ask, *, when, delayed=False, size=(300, 500)):
    return {"bid": bid, "ask": ask, "bid_size": size[0], "ask_size": size[1], "last": (bid + ask) / 2,
            "quote_time_ms": int(when.timestamp() * 1000), "recv_ts_ms": int(when.timestamp() * 1000),
            "delayed": delayed}


class FakeQuotes:
    """SPY alternates 1- and 2-cent spreads at $600; AAPL has a locked, a delayed, a stale and a missing quote."""

    def __init__(self, clock):
        self.clock, self.calls = clock, 0

    async def __call__(self, symbols):
        now = self.clock()
        self.calls += 1
        spy = quote(599.99, 600.00, when=now) if self.calls % 2 else quote(599.99, 600.01, when=now)
        aapl = {1: quote(250.0, 250.0, when=now), 2: quote(249.99, 250.01, when=now, delayed=True),
                3: quote(249.99, 250.01, when=now - timedelta(minutes=5)), 4: None}.get(self.calls,
                                                                                     quote(249.99, 250.0, when=now))
        out = {"SPY": spy}
        if aapl is not None:
            out["AAPL"] = aapl
        return out


class MeasureTests(unittest.TestCase):
    def run_measure(self, start=OPEN_DAY, **kwargs):
        clock = Clock(start)
        fake = FakeQuotes(clock)
        data = asyncio.run(ms.measure(["SPY", "AAPL"], interval_s=15, minutes=2.5, quote_fn=fake, now_fn=clock,
                                      sleep=clock.sleep, log=lambda text: None, **kwargs))
        return data, fake

    def test_statistics_and_skip_reasons(self):
        data, fake = self.run_measure()
        self.assertEqual(fake.calls, 10)
        self.assertTrue(data["regular_hours_only"])
        spy = data["symbols"]["SPY"]
        self.assertEqual(spy["samples"], 10)
        one, two = 0.005 / 599.995 * 10_000, 0.01 / 600.0 * 10_000
        self.assertAlmostEqual(spy["half_spread_bps_median"], (one + two) / 2, places=3)
        self.assertAlmostEqual(spy["half_spread_bps_p75"], two, places=3)
        self.assertEqual((spy["bid_size_median"], spy["ask_size_median"]), (300, 500))
        self.assertIn("multiple of 100 shares", spy["size_units_note"])
        forty = ms.summarize("AAPL", [{"half_bps": 0.2, "half_usd": 0.005, "mid": 250, "bid_size": 80,
                                       "ask_size": 120}], {})
        self.assertIn("multiple of 40 shares", forty["size_units_note"])
        aapl = data["symbols"]["AAPL"]
        self.assertEqual(aapl["samples"], 6)
        self.assertEqual(aapl["skipped"], {"missing": 1, "locked_or_crossed": 1, "delayed": 1, "stale": 1,
                                           "absurd": 0})

    def test_stops_at_the_close_and_refuses_closed_markets(self):
        near_close = datetime(2026, 12, 15, 20, 59, 0, tzinfo=UTC)   # 15:59 ET
        data, fake = self.run_measure(start=near_close)
        self.assertEqual(data["rounds_taken"], 4)                     # 15:59:00, :15, :30, :45
        data, fake = self.run_measure(start=SATURDAY)
        self.assertEqual((data["rounds_taken"], fake.calls), (0, 0))
        data, fake = self.run_measure(start=SATURDAY, allow_closed=True)
        self.assertEqual(fake.calls, 10)
        self.assertFalse(data["regular_hours_only"])
        # costs.py never uses a plumbing-test file.
        self.assertEqual(costs.measured_profile("SPY", data, now=SATURDAY).source, "default")

    def test_failed_round_is_counted_not_fatal(self):
        clock = Clock(OPEN_DAY)
        calls = []

        async def flaky(symbols):
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("HTTP 502")
            return {"SPY": quote(599.99, 600.01, when=clock())}

        data = asyncio.run(ms.measure(["SPY"], interval_s=15, minutes=1, quote_fn=flaky, now_fn=clock,
                                      sleep=clock.sleep, log=lambda text: None))
        self.assertEqual((data["request_errors"], data["rounds_taken"], data["symbols"]["SPY"]["samples"]), (1, 3, 3))

    def test_percentile(self):
        self.assertEqual(ms.percentile([1, 2, 3, 4], 0.75), 3.25)
        self.assertEqual(ms.percentile([5], 0.75), 5)
        self.assertIsNone(ms.percentile([], 0.5))

    def test_cli_writes_a_file_costs_can_use(self):
        clock = Clock(OPEN_DAY)
        fake = FakeQuotes(clock)
        with TemporaryDirectory() as folder:
            out = Path(folder) / "spread_calibration.json"
            with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()):
                code = ms.main(["--symbols", "SPY,AAPL", "--interval", "15", "--minutes", "8", "--out", str(out)],
                               quote_fn=fake, now_fn=clock, sleep=clock.sleep)
            self.assertEqual(code, 0)
            data = json.loads(out.read_text())
            self.assertEqual(data["symbols"]["SPY"]["samples"], 32)
            self.assertIn("default table 0.4 bp", stdout.getvalue())
            profile = costs.profile_for("SPY", "measured", calibration_path=out, now=clock())
            self.assertEqual(profile.source, "measured")
            self.assertAlmostEqual(profile.half_spread_bps, data["symbols"]["SPY"]["half_spread_bps_p75"])
            self.assertFalse(any(word in out.read_text().lower() for word in ("token", "secret", "authorization")))

    def test_cli_refuses_a_closed_market_without_flag(self):
        with redirect_stderr(io.StringIO()) as stderr:
            code = ms.main(["--out", "unused.json"], quote_fn=None, now_fn=lambda: SATURDAY)
        self.assertEqual(code, 2)
        self.assertIn("closed", stderr.getvalue())

    def test_bad_arguments(self):
        for argv in (["--interval", "0.5"], ["--minutes", "500"], ["--symbols", ""]):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                ms.parse_args(argv)


if __name__ == "__main__":
    unittest.main()
