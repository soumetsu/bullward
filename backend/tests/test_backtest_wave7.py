"""Wave 7 engine additions: defaults unchanged, execution delay, no look-ahead, exit profiles, daily bars."""
from datetime import UTC, date, datetime, timedelta
import random
import unittest
from unittest import mock

from backend import backtest, exits
from backend.backtest import BacktestRequest, run_engine, signal_series, simulate_bars
from backend.tests.test_backtest_engine import OPEN, bar, request, run_with_votes, stamp, synthetic
from backend.timeframes import session_bounds


def drifting(count, drift, seed=3, start=100.0):
    """1-minute bars with a per-bar drift (negative = adverse for long-only strategies)."""
    rng = random.Random(seed)
    out, price = [], start
    for index in range(count):
        o = price
        c = max(1.0, o * (1 + drift + rng.gauss(0, 0.0015)))
        h = max(o, c) * (1 + abs(rng.gauss(0, 0.0007)))
        l = min(o, c) * (1 - abs(rng.gauss(0, 0.0007)))
        minute = index % 390 + (index // 390) * 24 * 60  # consecutive sessions in July 2026 (Wed, Thu, ...)
        out.append(bar(minute, o, h, l, c))
        price = c
    return out


def daily_bars(prices, start=date(2025, 3, 3)):
    """(open, high, low, close) per regular session, stamped at the session open."""
    out, day = [], start
    for o, h, l, c in prices:
        while not session_bounds(day):
            day += timedelta(days=1)
        moment = session_bounds(day)[0]
        out.append({"timestamp": moment.strftime("%Y-%m-%dT%H:%M:%SZ"), "open": o, "high": h, "low": l, "close": c,
                    "volume": 1000, "bid": None, "ask": None})
        day += timedelta(days=1)
    return out


class DefaultsUnchangedTests(unittest.TestCase):
    # Golden values produced by the committed (pre-Wave 7) backtest.py on the same inputs.
    GOLDEN = {"ema_cross": (158.807245, 16, 15.25886), "rsi": (195.463069, 26, 14.546008),
              "macd": (613.869247, 23, 63.689944)}
    EXTRA = {"ema_cross": {}, "rsi": {"allow_short": True}, "macd": {"max_hold_bars": 10}}

    def test_default_request_reproduces_pre_wave7_numbers(self):
        bars = synthetic(390)
        for strategy, (net, trades, sharpe) in self.GOLDEN.items():
            kwargs = dict(symbol="TEST", source="webull", start=OPEN, end=OPEN + timedelta(hours=7),
                          strategy=strategy, **self.EXTRA[strategy])
            for extra in ({}, {"exec_delay_ms": 0}):
                with self.subTest(strategy=strategy, extra=extra):
                    report = run_engine(bars, BacktestRequest(**kwargs, **extra))
                    self.assertAlmostEqual(report["metrics"]["net_pnl"], net, places=5)
                    self.assertEqual(report["metrics"]["trades"], trades)
                    self.assertAlmostEqual(report["metrics"]["sharpe"], sharpe, places=4)
                    self.assertNotIn("delay_cost", report["metrics"]["costs"])

    def test_new_intervals_are_accepted_and_old_ones_still_work(self):
        for minutes in (1, 5, 15, 30, 60, 390):
            self.assertEqual(request(interval_minutes=minutes).interval_minutes, minutes)
        with self.assertRaises(ValueError):
            request(interval_minutes=2)

    def test_effective_delay_defaults(self):
        self.assertEqual(backtest.effective_delay_ms(request()), 0)
        self.assertEqual(backtest.effective_delay_ms(request(horizon="scalp")), 2000)
        self.assertEqual(backtest.effective_delay_ms(request(horizon="swing")), 1000)
        self.assertEqual(backtest.effective_delay_ms(request(horizon="scalp", exec_delay_ms=0)), 0)


class ExecutionDelayTests(unittest.TestCase):
    def test_delay_moves_fills_against_the_order_using_the_completed_bar(self):
        bars = [bar(0, 100, 100.5, 99.5, 100), bar(1, 100, 101, 99.8, 100.5), bar(2, 101, 101.2, 100.8, 101),
                bar(3, 101, 101, 101, 101)]
        base = run_with_votes(bars, [1, 0, 0, 0], request(max_hold_bars=2))
        slow = run_with_votes(bars, [1, 0, 0, 0], request(max_hold_bars=2, exec_delay_ms=15_000))
        b, s = base["trades"][0], slow["trades"][0]
        # Entry delay estimated from bar 0 (the completed signal bar): 0.5 x range 1.0 x sqrt(15s / 60s) = 0.25.
        self.assertAlmostEqual(s["entry_price"] - b["entry_price"], 0.25)
        # The max-hold exit at bar 2's close uses bar 2's own completed range 0.4: 0.5 x 0.4 x 0.5 = 0.1 lower.
        self.assertAlmostEqual(b["exit_price"] - s["exit_price"], 0.1)
        self.assertGreater(slow["totals"]["delay_cost"], 0)
        self.assertLess(s["net_pnl"], b["net_pnl"])

    def test_delay_is_capped_at_half_the_bar_range(self):
        completed = {"high": 101.0, "low": 99.0}
        self.assertEqual(backtest.delay_adverse(completed, 0, 1), 0.0)
        self.assertAlmostEqual(backtest.delay_adverse(completed, 60_000, 1), 1.0)
        self.assertAlmostEqual(backtest.delay_adverse(completed, 600_000, 1), 1.0)
        self.assertAlmostEqual(backtest.delay_adverse(completed, 15_000, 1), 0.5)

    def test_more_delay_never_improves_results_on_an_adverse_series(self):
        bars = drifting(390 * 2, drift=-0.0002)
        delays = (0, 250, 1000, 4000, 15_000, 60_000)
        nets, entries = [], []
        for delay in delays:
            result = simulate_bars(bars, request(strategy="ema_cross", exec_delay_ms=delay))
            nets.append(result["ending_equity"])
            entries.append([(t["entry_time"], t["exit_time"], t["entry_price"], t["exit_price"])
                            for t in result["trades"]])
        self.assertGreater(len(entries[0]), 10)
        for slower, faster in zip(nets[1:], nets):
            self.assertLessEqual(slower, faster)
        self.assertLess(nets[-1], nets[0])
        # Same decisions and timing; every fill is equal or worse for the trader (long only here).
        for slower, faster in zip(entries[1:], entries):
            self.assertEqual([t[:2] for t in slower], [t[:2] for t in faster])
            for s, f in zip(slower, faster):
                self.assertGreaterEqual(s[2], f[2])
                self.assertLessEqual(s[3], f[3])

    def test_limit_target_fills_pay_no_delay(self):
        bars = [bar(0, 100, 100.5, 99.5, 100), bar(1, 100, 101, 99.8, 100.5),
                bar(2, 101, 102.5, 100.8, 102.2), bar(3, 102, 102, 102, 102)]
        slow = run_with_votes(bars, [1, 0, 0, 0], request(exec_delay_ms=30_000))
        trade, = slow["trades"]
        self.assertEqual(trade["exit_reason"], "target")
        self.assertAlmostEqual(trade["exit_price"], 102)


class NoLookAheadTests(unittest.TestCase):
    STRATEGIES = ("ema_cross", "rsi", "macd", "vwap", "orb", "adx", "RSI+EMA+VWAP")

    def test_changing_future_bars_never_changes_past_decisions_or_fills(self):
        bars = synthetic(390 * 2)
        cut = 500
        rng = random.Random(11)
        future = []
        for item in bars[cut:]:
            shift = rng.uniform(-3, 3)
            future.append({**item, "open": item["open"] + shift, "high": item["high"] + shift + 1,
                           "low": item["low"] + shift - 1, "close": item["close"] + shift})
        altered = bars[:cut] + future
        boundary = bars[cut]["timestamp"]
        for strategy in self.STRATEGIES:
            for profile in (None, exits.default_profile("intraday").to_dict()):
                with self.subTest(strategy=strategy, profile=bool(profile)):
                    req = request(strategy=strategy, exit_profile=profile, exec_delay_ms=1000)
                    _, _, votes = signal_series(strategy, bars)
                    _, _, changed = signal_series(strategy, altered)
                    self.assertEqual(votes[:cut], changed[:cut])
                    a, b = simulate_bars(bars, req), simulate_bars(altered, req)
                    past_a = [t for t in a["trades"] if t["exit_time"] < boundary]
                    past_b = [t for t in b["trades"] if t["exit_time"] < boundary]
                    self.assertGreater(len(past_a), 10)
                    self.assertEqual(past_a, past_b)
                    self.assertNotEqual(a["trades"], b["trades"])  # the future did change
                    self.assertEqual(a["curve"][:cut], b["curve"][:cut])

    def test_signal_on_a_bar_close_fills_at_the_next_open(self):
        bars = [bar(0, 100, 100.5, 99.5, 100), bar(1, 105, 106, 104, 105.5), bar(2, 105, 105, 105, 105)]
        result = run_with_votes(bars, [1, 0, 0], request(half_spread_bps=0, min_half_spread=0, slippage_bps=0,
                                                         target_atr=0, max_hold_bars=1))
        trade, = result["trades"]
        self.assertEqual(trade["entry_time"], stamp(1))
        self.assertEqual(trade["entry_reference"], 105)  # bar 1's open, not bar 0's close

    def test_trade_from_only_warms_up(self):
        bars = synthetic(390)
        req = request(strategy="ema_cross")
        _, _, votes = signal_series("ema_cross", bars)
        atrs = backtest.atr_series(bars, req.atr_period)
        plan = {"primary": "ema_cross", "votes": {"ema_cross": votes}, "atrs": atrs, "trade_from": 200}
        warm = simulate_bars(bars, req, plan)
        self.assertEqual(len(warm["curve"]), 390 - 200)
        self.assertTrue(all(t["entry_time"] > bars[200]["timestamp"] for t in warm["trades"]))
        # Precomputed votes over the whole series equal in-loop computation when nothing is skipped.
        full = simulate_bars(bars, req, {"primary": "ema_cross", "votes": {"ema_cross": votes}, "atrs": atrs})
        self.assertEqual(full["trades"], simulate_bars(bars, req)["trades"])
        with self.assertRaises(ValueError):
            simulate_bars(bars, req, {"primary": "ema_cross", "votes": {"ema_cross": votes[:-1]}})


class ExitProfileTests(unittest.TestCase):
    def test_gap_through_the_stop_fills_at_the_open(self):
        profile = exits.default_profile("scalp").to_dict()  # stop 1.0 ATR
        bars = [bar(0, 100, 100.5, 99.5, 100), bar(1, 100, 100.4, 99.6, 100.2), bar(2, 97, 97.5, 96.5, 97),
                bar(3, 97, 97, 97, 97)]
        result = run_with_votes(bars, [1, 0, 0, 0], request(exit_profile=profile))
        trade, = result["trades"]
        self.assertEqual(trade["exit_reason"], "stop_loss_gap")
        self.assertEqual(trade["exit_reference"], 97)
        self.assertAlmostEqual(trade["stop"], 99)

    def test_scale_out_books_a_partial_with_pro_rata_entry_costs(self):
        profile = {**exits.default_profile("swing").to_dict(), "trail_atr": None, "breakeven_after_r": None,
                   "max_hold_bars": None}
        # stop 2.5 ATR (ATR 1) -> risk unit 2.5 -> scale-out level at +5.0 (2R) for half.
        bars = [bar(0, 100, 100.5, 99.5, 100), bar(1, 100, 101, 99.8, 100.5), bar(2, 101, 105.5, 100.8, 104),
                bar(3, 104, 104.5, 103.5, 104), bar(4, 104, 104, 104, 104)]
        result = run_with_votes(bars, [1, 0, 0, 0, 0], request(exit_profile=profile, risk_pct=0.01))
        trade, = result["trades"]
        first, second = trade["legs"]
        self.assertEqual(first["exit_reason"], "scale_out")
        self.assertAlmostEqual(first["exit_price"], 105.0)  # limit: no spread, slippage or delay
        self.assertEqual(trade["quantity"], 39)  # floor(100 / (2.5 + 0.01))
        self.assertEqual(first["quantity"] + second["quantity"], trade["quantity"])
        self.assertEqual(first["quantity"], 19)
        self.assertEqual(first["entry_time"], second["entry_time"])
        self.assertAlmostEqual(trade["net_pnl"], result["ending_equity"] - 10_000, places=4)
        total_costs = sum(result["totals"].values())
        self.assertAlmostEqual(trade["costs"], total_costs, places=4)

    def test_profile_signal_reversal_exits_at_the_next_open(self):
        profile = {**exits.default_profile("intraday").to_dict(), "regime_exit": False}
        bars = [bar(0, 100, 100.5, 99.5, 100), bar(1, 100, 100.6, 99.9, 100.3), bar(2, 100.3, 100.8, 100.1, 100.6),
                bar(3, 100.6, 100.7, 100.5, 100.6)]
        result = run_with_votes(bars, [1, 0, -1, 0], request(exit_profile=profile))
        trade, = result["trades"]
        self.assertEqual(trade["exit_reason"], "signal_reversal")
        self.assertEqual(trade["exit_time"], stamp(3))
        self.assertEqual(trade["exit_reference"], 100.6)

    def test_invalid_profile_is_rejected(self):
        with self.assertRaises(ValueError):
            simulate_bars(synthetic(30), request(exit_profile={"horizon": "weekly", "stop_atr": 1}))


class DailySwingTests(unittest.TestCase):
    def test_swing_holds_overnight_and_a_gap_stop_fills_at_the_open(self):
        bars = daily_bars([(100, 101, 99, 100), (100, 102, 99.5, 101), (101, 103, 100.5, 102),
                           (95, 96, 94, 95.5), (95, 95, 95, 95)])
        req = request(interval_minutes=390, flatten_eod=False, stop_atr=2, target_atr=0, horizon="swing",
                      exec_delay_ms=0)
        result = run_with_votes(bars, [1, 0, 0, 0, 0], req)
        trade, = result["trades"]
        self.assertEqual(trade["entry_time"], bars[1]["timestamp"])
        self.assertEqual(trade["exit_time"], bars[3]["timestamp"])
        self.assertEqual(trade["exit_reason"], "stop_gap")
        self.assertEqual(trade["exit_reference"], 95)  # the gap open, not the 98 stop
        self.assertEqual(trade["bars_held"], 3)

    def test_flat_by_close_closes_daily_positions_each_session(self):
        bars = daily_bars([(100, 101, 99, 100), (100, 102, 99.5, 101), (101, 103, 100.5, 102)])
        req = request(interval_minutes=390, stop_atr=5, target_atr=0)
        result = run_with_votes(bars, [1, 0, 0], req)
        self.assertEqual(result["trades"], [])  # every daily bar is the last of its session: no carry


if __name__ == "__main__":
    unittest.main()
