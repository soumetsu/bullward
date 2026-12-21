"""Deterministic tests for the Tier 1 risk layer: gates, sizing, 0DTE rules and exits."""
from datetime import UTC, date, datetime, timedelta
import importlib
import sys
import types
import unittest
from unittest import mock

from backend import risk
from backend.risk import (EASTERN, ExitPlan, LiquidityLimits, OPTION_LIMITS, ZERO_DTE_LIMITS, average_true_range,
                          atr_stop_distance, build_exit_plan, entry_gates, evaluate_exit, expiry_gate,
                          flatten_deadline, flatten_time, is_zero_dte, option_contracts, position_size,
                          zero_dte_entry_allowed, zero_dte_phase)

# Summer (EDT, UTC-4) trading day, 12:00 ET.
NOW = datetime(2026, 7, 15, 16, 0, tzinfo=UTC)
NOW_MS = int(NOW.timestamp() * 1000)


def quote(**overrides):
    q = dict(symbol="SPY260717C00500000", kind="CALL", strike=500.0, expiry="2026-07-17",
             bid=2.00, ask=2.05, bid_size=50, ask_size=40, volume=5_000, open_interest=10_000,
             quote_time_ms=NOW_MS - 1_000, recv_ts_ms=NOW_MS - 900)
    q.update(overrides)
    return q


def et(y, mo, d, h, mi, s=0):
    return datetime(y, mo, d, h, mi, s, tzinfo=EASTERN)


class EntryGateTests(unittest.TestCase):
    def test_clean_quote_passes(self):
        result = entry_gates(quote(), now=NOW, spot_time_ms=NOW_MS - 500)
        self.assertTrue(result.ok, result.to_dict())
        self.assertAlmostEqual(result.metrics["spread"], 0.05)
        self.assertEqual(result.metrics["quote_age_ms"], 1_000)

    def test_wide_absolute_spread(self):
        result = entry_gates(quote(bid=10.0, ask=10.80), now=NOW, spot_time_ms=NOW_MS)
        self.assertIn("spread_abs_too_wide", result.codes)
        self.assertNotIn("spread_pct_too_wide", result.codes)

    def test_wide_percent_spread(self):
        result = entry_gates(quote(bid=0.10, ask=0.20), now=NOW, spot_time_ms=NOW_MS)
        self.assertEqual(result.codes, ("spread_pct_too_wide",))

    def test_spread_exactly_at_limit_passes(self):
        limits = LiquidityLimits(max_spread_abs=0.05, max_spread_pct=1.0)
        result = entry_gates(quote(bid=2.00, ask=2.05), now=NOW, spot_time_ms=NOW_MS, limits=limits)
        self.assertTrue(result.ok, result.to_dict())

    def test_one_sided_and_crossed(self):
        self.assertIn("one_sided_quote", entry_gates(quote(bid=0), now=NOW, spot_time_ms=NOW_MS).codes)
        self.assertIn("one_sided_quote", entry_gates(quote(ask=None), now=NOW, spot_time_ms=NOW_MS).codes)
        self.assertIn("crossed_quote", entry_gates(quote(bid=2.1, ask=2.0), now=NOW, spot_time_ms=NOW_MS).codes)

    def test_sizes_volume_open_interest(self):
        result = entry_gates(quote(bid_size=0, ask_size=None, volume=10, open_interest=None),
                             now=NOW, spot_time_ms=NOW_MS)
        self.assertEqual(set(result.codes), {"bid_size_too_small", "missing_ask_size", "volume_too_low",
                                             "missing_open_interest"})

    def test_stale_quote(self):
        old = NOW_MS - OPTION_LIMITS.max_quote_age_ms - 1
        result = entry_gates(quote(quote_time_ms=old, recv_ts_ms=old), now=NOW, spot_time_ms=old)
        self.assertIn("stale_quote", result.codes)
        edge = NOW_MS - OPTION_LIMITS.max_quote_age_ms
        self.assertTrue(entry_gates(quote(quote_time_ms=edge, recv_ts_ms=None), now=NOW, spot_time_ms=edge).ok)

    def test_missing_and_future_timestamp(self):
        self.assertIn("missing_quote_time",
                      entry_gates(quote(quote_time_ms=None, recv_ts_ms=None), now=NOW, spot_time_ms=NOW_MS).codes)
        future = NOW_MS + 5_000
        self.assertIn("quote_time_in_future",
                      entry_gates(quote(quote_time_ms=future, recv_ts_ms=None), now=NOW, spot_time_ms=future).codes)

    def test_fifteen_minute_delayed_option_vs_realtime_spot(self):
        delayed = NOW_MS - 15 * 60_000
        # Fresh receipt but stamped 15 minutes ago, and a delay flag from the sandbox feed.
        q = quote(quote_time_ms=delayed, recv_ts_ms=NOW_MS - 100, delay_minutes=15)
        result = entry_gates(q, now=NOW, spot_time_ms=NOW_MS - 200)
        self.assertTrue({"delayed_quote", "stale_quote", "delayed_feed", "spot_option_desync"} <= set(result.codes))

    def test_spot_desync_even_when_fresh_enough(self):
        q = quote(quote_time_ms=NOW_MS - 1_000, recv_ts_ms=None)
        result = entry_gates(q, now=NOW, spot_time_ms=NOW_MS - 1_000 + OPTION_LIMITS.max_spot_skew_ms + 1)
        self.assertEqual(result.codes, ("spot_option_desync",))

    def test_missing_spot_time_rejected_for_options(self):
        self.assertIn("missing_spot_time", entry_gates(quote(), now=NOW).codes)
        self.assertNotIn("missing_spot_time", entry_gates(quote(), now=NOW, limits=risk.STOCK_LIMITS).codes)

    def test_legacy_option_chain_field_names(self):
        q = quote(quote_time_ms=None, recv_ts_ms=None, time=NOW_MS - 2_000, delay=0)
        self.assertTrue(entry_gates(q, now=NOW, spot_time_ms=NOW_MS).ok)
        self.assertIn("delayed_quote", entry_gates(dict(q, delay=15), now=NOW, spot_time_ms=NOW_MS).codes)

    def test_zero_dte_limits_are_tighter(self):
        q = quote(bid=2.00, ask=2.15, quote_time_ms=NOW_MS - 6_000, recv_ts_ms=None)
        self.assertTrue(entry_gates(q, now=NOW, spot_time_ms=NOW_MS - 6_000).ok)
        codes = entry_gates(q, now=NOW, spot_time_ms=NOW_MS - 6_000, limits=ZERO_DTE_LIMITS).codes
        self.assertIn("spread_abs_too_wide", codes)
        self.assertIn("stale_quote", codes)

    def test_reasons_serialize(self):
        data = entry_gates(quote(bid=0), now=NOW, spot_time_ms=NOW_MS).to_dict()
        self.assertFalse(data["ok"])
        self.assertEqual(data["reasons"][0]["code"], "one_sided_quote")
        self.assertTrue(data["reasons"][0]["message"])

    def test_naive_now_rejected(self):
        with self.assertRaises(ValueError):
            entry_gates(quote(), now=datetime(2026, 7, 15, 12), spot_time_ms=NOW_MS)


class SizingTests(unittest.TestCase):
    def test_formula(self):
        # floor(10000 * 0.01 / ((0.50 + 0.05) * 100)) = floor(1.818) = 1
        self.assertEqual(position_size(10_000, 0.01, 0.50, 0.05, 100), 1)
        # Shares: floor(50000 * 0.005 / (1.20 + 0.05)) = 200
        self.assertEqual(position_size(50_000, 0.005, 1.20, 0.05), 200)

    def test_exact_boundary_uses_decimal(self):
        # 1000 * 0.01 / (0.1 * 100) == 1 exactly; float math would give 0.999...
        self.assertEqual(position_size(1_000, 0.01, 0.1, 0, 100), 1)
        self.assertEqual(position_size(300, 0.1, 0.1, 0.2, 100), 1)

    def test_zero_when_risk_below_one_unit(self):
        self.assertEqual(position_size(1_000, 0.01, 0.50, 0.05, 100), 0)

    def test_invalid_inputs_zero_never_negative(self):
        for args in ((0, 0.01, 1), (-5_000, 0.01, 1), (10_000, 0, 1), (10_000, -0.01, 1), (10_000, 1.5, 1),
                     (10_000, 0.01, 0), (10_000, 0.01, -1), (None, 0.01, 1), ("abc", 0.01, 1),
                     (float("nan"), 0.01, 1), (float("inf"), 0.01, 1)):
            self.assertEqual(position_size(*args), 0, args)
        self.assertEqual(position_size(10_000, 0.01, 1, slippage=-0.5), 0)
        self.assertEqual(position_size(10_000, 0.01, 1, multiplier=0), 0)

    def test_option_contracts(self):
        # Premium 2.00, 25% stop = 0.50/share, slippage 0.05 -> 55 per contract; 25000*1% = 250 -> 4
        self.assertEqual(option_contracts(25_000, 0.01, 2.00, 0.25, 0.05), 4)
        self.assertEqual(option_contracts(25_000, 0.01, 0, 0.25), 0)
        self.assertEqual(option_contracts(25_000, 0.01, 2.00, 0), 0)
        self.assertEqual(option_contracts(25_000, 0.01, 2.00, 1.5), 0)

    def test_atr(self):
        highs = [11, 12, 13, 12, 14]
        lows = [9, 10, 11, 10, 12]
        closes = [10, 11, 12, 11, 13]
        # True ranges: 2, 2, 2, 3 -> period 2: avg(2,2)=2, then (2+2)/2=2, then (2+3)/2=2.5
        self.assertAlmostEqual(average_true_range(highs, lows, closes, period=2), 2.5)
        self.assertIsNone(average_true_range(highs, lows, closes, period=14))
        self.assertIsNone(average_true_range([1, 2], [2, 3], [1, 2], period=1))  # high < low
        self.assertAlmostEqual(atr_stop_distance(2.0, 1.5), 3.0)
        self.assertEqual(atr_stop_distance(None), 0.0)
        self.assertEqual(atr_stop_distance(-1), 0.0)
        self.assertEqual(position_size(10_000, 0.01, atr_stop_distance(None)), 0)


class ZeroDteTests(unittest.TestCase):
    def test_detect_zero_dte_uses_eastern_date(self):
        # 01:00 UTC on July 16 is still July 15 in New York.
        late = datetime(2026, 7, 16, 1, 0, tzinfo=UTC)
        self.assertTrue(is_zero_dte("2026-07-15", late))
        self.assertFalse(is_zero_dte("2026-07-16", late))
        self.assertTrue(is_zero_dte(date(2026, 7, 15), et(2026, 7, 15, 9, 31)))

    def test_flatten_time_is_dst_aware(self):
        cases = {
            "2026-01-15": datetime(2026, 1, 15, 20, 30, tzinfo=UTC),   # EST
            "2026-03-06": datetime(2026, 3, 6, 20, 30, tzinfo=UTC),    # Friday before spring forward
            "2026-03-09": datetime(2026, 3, 9, 19, 30, tzinfo=UTC),    # Monday after spring forward (EDT)
            "2026-07-15": datetime(2026, 7, 15, 19, 30, tzinfo=UTC),   # EDT
            "2026-10-30": datetime(2026, 10, 30, 19, 30, tzinfo=UTC),  # Friday before fall back
            "2026-11-02": datetime(2026, 11, 2, 20, 30, tzinfo=UTC),   # Monday after fall back (EST)
        }
        for expiry, expected in cases.items():
            self.assertEqual(flatten_time(expiry), expected, expiry)
            self.assertEqual(flatten_deadline(expiry), expected + timedelta(minutes=15), expiry)

    def test_phase_boundaries_summer_and_winter(self):
        for day, offset in ((date(2026, 7, 15), 4), (date(2026, 12, 15), 5)):
            def utc(h, m, s=0):
                return datetime(day.year, day.month, day.day, h + offset, m, s, tzinfo=UTC)
            self.assertEqual(zero_dte_phase(utc(15, 29, 59)), "open")
            self.assertEqual(zero_dte_phase(utc(15, 30)), "flatten")
            self.assertEqual(zero_dte_phase(utc(15, 44, 59)), "flatten")
            self.assertEqual(zero_dte_phase(utc(15, 45)), "deadline_passed")
            self.assertTrue(zero_dte_entry_allowed(utc(15, 29, 59)))
            self.assertFalse(zero_dte_entry_allowed(utc(15, 30)))

    def test_half_day_uses_the_same_cutoff_for_entry_and_exit_plan(self):
        expiry = "2026-11-27"
        cutoff = et(2026, 11, 27, 12, 55)
        self.assertEqual(flatten_time(expiry), cutoff)
        self.assertEqual(flatten_deadline(expiry), et(2026, 11, 27, 13, 0))
        self.assertEqual(expiry_gate(expiry, cutoff - timedelta(seconds=1)), [])
        self.assertEqual([reject.code for reject in expiry_gate(expiry, cutoff)], ["zero_dte_after_cutoff"])
        self.assertEqual(zero_dte_phase(cutoff), "flatten")
        plan = build_exit_plan(2, stop_pct=0.25, expiry=expiry, now=cutoff - timedelta(minutes=1))
        self.assertEqual(plan.time_cutoff, cutoff)

    def test_same_utc_time_differs_across_dst(self):
        # 19:30 UTC is 15:30 EDT (flatten) in July but 14:30 EST (open) in December.
        self.assertEqual(zero_dte_phase(datetime(2026, 7, 15, 19, 30, tzinfo=UTC)), "flatten")
        self.assertEqual(zero_dte_phase(datetime(2026, 12, 15, 19, 30, tzinfo=UTC)), "open")

    def test_expiry_gate(self):
        self.assertEqual(expiry_gate("2026-07-15", et(2026, 7, 15, 15, 29)), [])
        self.assertEqual([r.code for r in expiry_gate("2026-07-15", et(2026, 7, 15, 15, 30))],
                         ["zero_dte_after_cutoff"])
        self.assertEqual([r.code for r in expiry_gate("2026-07-14", et(2026, 7, 15, 10, 0))], ["expired_contract"])
        self.assertEqual(expiry_gate("2026-07-17", et(2026, 7, 15, 15, 50)), [])

    def test_epoch_ms_accepted(self):
        self.assertEqual(zero_dte_phase(int(et(2026, 7, 15, 15, 31).timestamp() * 1000)), "flatten")


class FrozenOrderTests(unittest.TestCase):
    def test_manual_opposite_option_never_becomes_a_sell_candidate(self):
        from backend import option_strategy

        code = "SPY260717C00500000"
        facts = {"sma": {"crossover": "down"}, "symbol": "SPY",
                 "account": {"positions": [{"symbol": code, "shares": 3, "instrument": "OPTION"}]}}
        with mock.patch.object(option_strategy.option_chain, "quotes",
                               return_value={code: quote(symbol=code)}) as fetch, \
                mock.patch.object(option_strategy.option_chain, "executable", return_value=2):
            plan = option_strategy.candidate(None, facts, NOW)
        self.assertNotIn("action", plan)
        fetch.assert_not_called()

    def test_put_exit_cannot_authorize_a_stock_buy_in_mixed_mode(self):
        from backend.decisions import _validate

        facts = {"mixed": True, "symbol": "SPY", "close": 500,
                 "sma": {"crossover": "up"}, "authorizing": {"direction": "up", "exit": True},
                 "account": {"cash": "50000", "shares": 0}, "order_size": 1,
                 "allowed_order": {"instrument": "option", "action": "sell",
                                   "code": "SPY260717P00500000", "position_id": "managed-put",
                                   "max_quantity": 1}}
        self.assertIsNotNone(_validate("buy", facts)[1])


class ExitPlanTests(unittest.TestCase):
    def test_build_long_plan(self):
        plan = build_exit_plan(2.00, stop_pct=0.25, take_profit_pct=0.5, trail_pct=0.10,
                               expiry="2026-07-15", now=et(2026, 7, 15, 10, 0))
        self.assertEqual((plan.stop_loss, plan.take_profit, plan.trail_distance), (1.5, 3.0, 0.2))
        self.assertTrue(plan.zero_dte)
        self.assertEqual(plan.time_cutoff, et(2026, 7, 15, 15, 30))
        self.assertEqual(ExitPlan.from_dict(plan.to_dict()), plan)

    def test_r_multiple_and_atr_stop(self):
        plan = build_exit_plan(100, stop_distance=atr_stop_distance(2.0, 1.5), take_profit_r=2)
        self.assertEqual((plan.stop_loss, plan.take_profit), (97.0, 106.0))
        short = build_exit_plan(100, side="short", stop_distance=3, take_profit_r=1)
        self.assertEqual((short.stop_loss, short.take_profit), (103.0, 97.0))

    def test_cutoff_is_earliest(self):
        plan = build_exit_plan(2, stop_pct=0.25, time_cutoff=et(2026, 7, 15, 11, 0), expiry="2026-07-17")
        self.assertEqual(plan.time_cutoff, et(2026, 7, 15, 11, 0))
        plan = build_exit_plan(2, stop_pct=0.25, time_cutoff=et(2026, 7, 20, 11, 0), expiry="2026-07-17")
        self.assertEqual(plan.time_cutoff, et(2026, 7, 17, 15, 30))

    def test_invalid_plans(self):
        for kwargs in (dict(entry_price=0, stop_pct=0.2), dict(entry_price=2, stop_pct=0.2, stop_distance=0.4),
                       dict(entry_price=2), dict(entry_price=2, stop_distance=2), dict(entry_price=2, stop_pct=-1),
                       dict(entry_price=2, stop_pct=0.2, take_profit=1.5), dict(entry_price=2, stop_pct=0.2, side="x"),
                       dict(entry_price=2, stop_pct=0.2, trail_distance=-1),
                       dict(entry_price=2, stop_pct=0.2, take_profit=3, take_profit_r=2)):
            with self.assertRaises(ValueError, msg=kwargs):
                build_exit_plan(**kwargs)


class EvaluateExitTests(unittest.TestCase):
    plan = ExitPlan("long", 2.00, 1.50, 3.00, None, et(2026, 7, 15, 15, 30), True)

    def bar(self, o, h, l, c, minute=0):
        return {"open": o, "high": h, "low": l, "close": c, "timestamp": et(2026, 7, 15, 11, minute).isoformat()}

    def test_hold(self):
        d = evaluate_exit(self.plan, self.bar(2.0, 2.4, 1.6, 2.2))
        self.assertEqual((d.action, d.reason, d.high_water), ("hold", None, 2.4))

    def test_intrabar_low_hits_stop(self):
        d = evaluate_exit(self.plan, self.bar(2.0, 2.1, 1.5, 1.9))
        self.assertEqual((d.action, d.reason, d.price), ("exit", "stop_loss", 1.5))

    def test_gap_through_stop_fills_at_open(self):
        d = evaluate_exit(self.plan, self.bar(1.2, 1.3, 1.1, 1.25))
        self.assertEqual((d.reason, d.price), ("stop_loss", 1.2))

    def test_intrabar_high_hits_target(self):
        d = evaluate_exit(self.plan, self.bar(2.5, 3.1, 2.4, 2.9))
        self.assertEqual((d.action, d.reason, d.price), ("exit", "take_profit", 3.0))

    def test_stop_wins_tie(self):
        d = evaluate_exit(self.plan, self.bar(2.0, 3.5, 1.4, 2.0))
        self.assertEqual(d.reason, "stop_loss")

    def test_trailing_stop_uses_prior_high_water(self):
        plan = ExitPlan("long", 2.00, 1.50, None, 0.30, None, False)
        first = evaluate_exit(plan, self.bar(2.0, 2.6, 2.35, 2.5))  # trail from entry 1.70 not hit
        self.assertEqual((first.action, first.high_water), ("hold", 2.6))
        second = evaluate_exit(plan, self.bar(2.5, 2.55, 2.29, 2.3), high_water=first.high_water)
        self.assertEqual((second.action, second.reason), ("exit", "trailing_stop"))
        self.assertAlmostEqual(second.price, 2.3)
        # Hard stop dominates while trail is below it.
        low = evaluate_exit(plan, self.bar(1.6, 1.6, 1.4, 1.5), high_water=1.7)
        self.assertEqual((low.reason, low.price), ("stop_loss", 1.5))

    def test_zero_dte_flatten_and_time_cutoff(self):
        bar = {"open": 2.1, "high": 2.2, "low": 2.0, "close": 2.15}
        self.assertEqual(evaluate_exit(self.plan, bar, now=et(2026, 7, 15, 15, 29, 59)).action, "hold")
        d = evaluate_exit(self.plan, bar, now=et(2026, 7, 15, 15, 30))
        self.assertEqual((d.action, d.reason, d.price), ("exit", "zero_dte_flatten", 2.15))
        swing = ExitPlan("long", 2.0, 1.5, None, None, et(2026, 7, 17, 15, 30), False)
        self.assertEqual(evaluate_exit(swing, bar, now=et(2026, 7, 17, 15, 40)).reason, "time_cutoff")
        # Stop still wins over the time cutoff in the same bar.
        crash = {"open": 1.6, "high": 1.6, "low": 1.4, "close": 1.45}
        self.assertEqual(evaluate_exit(self.plan, crash, now=et(2026, 7, 15, 15, 35)).reason, "stop_loss")

    def test_quote_marks_long_at_bid(self):
        q = {"bid": 1.49, "ask": 1.60, "quote_time_ms": int(et(2026, 7, 15, 11, 0).timestamp() * 1000)}
        d = evaluate_exit(self.plan, q)
        self.assertEqual((d.reason, d.price), ("stop_loss", 1.5))
        self.assertEqual(evaluate_exit(self.plan, {"bid": 1.55, "ask": 3.10}).action, "hold")

    def test_short_side(self):
        plan = ExitPlan("short", 100.0, 103.0, 97.0, None, None, False)
        self.assertEqual(evaluate_exit(plan, {"open": 100, "high": 103, "low": 99, "close": 101}).reason,
                         "stop_loss")
        self.assertEqual(evaluate_exit(plan, {"open": 100, "high": 104, "low": 96, "close": 100}).reason,
                         "stop_loss")
        self.assertEqual(evaluate_exit(plan, {"open": 99, "high": 99.5, "low": 96.5, "close": 97}).reason,
                         "take_profit")

    def test_dict_plan_and_missing_prices(self):
        d = evaluate_exit(self.plan.to_dict(), self.bar(2.0, 2.1, 1.9, 2.0))
        self.assertEqual(d.action, "hold")
        self.assertEqual(evaluate_exit(self.plan, {}).reason, "no_price")


def _load_option_strategy():
    """Import option_strategy; stub network-bound siblings when optional deps are not installed."""
    try:
        return importlib.import_module("backend.option_strategy"), {}
    except ImportError:
        pass
    stubs = {}
    for name in ("venues", "option_chain", "paper", "workspace", "webull"):
        mod = types.ModuleType(f"backend.{name}")
        stubs[f"backend.{name}"] = mod
    stubs["backend.paper"].transaction = None
    stubs["backend.workspace"].workspace = None
    return None, stubs


class OptionStrategyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        module, stubs = _load_option_strategy()
        cls._patch = None
        if module is None:
            cls._patch = mock.patch.dict(sys.modules, stubs)
            cls._patch.start()
            sys.modules.pop("backend.option_strategy", None)
            module = importlib.import_module("backend.option_strategy")
        cls.os = module

    @classmethod
    def tearDownClass(cls):
        if cls._patch:
            cls._patch.stop()

    def contracts(self):
        base = dict(kind="CALL", bid=2.00, ask=2.05, bid_size=50, ask_size=50, volume=5_000,
                    open_interest=10_000, quote_time_ms=NOW_MS - 500)
        return [
            dict(base, symbol="SPY260715C00500000", expiry="2026-07-15", strike=500.0),  # 0DTE, nearest
            dict(base, symbol="SPY260717C00501000", expiry="2026-07-17", strike=501.0, bid=1.0, ask=1.5),
            dict(base, symbol="SPY260717C00502000", expiry="2026-07-17", strike=502.0),
            dict(base, symbol="SPY260717P00500000", expiry="2026-07-17", strike=500.0, kind="PUT"),
        ]

    def test_select_skips_wide_spread_and_zero_dte_by_default(self):
        q, gate, rejected = self.os.select_contract(self.contracts(), "CALL", 500.0, now=NOW, spot_time_ms=NOW_MS)
        self.assertEqual(q["symbol"], "SPY260717C00502000")
        self.assertTrue(gate["ok"])
        self.assertEqual(rejected["SPY260715C00500000"], ["zero_dte_disabled"])
        self.assertIn("spread_pct_too_wide", rejected["SPY260717C00501000"])
        self.assertNotIn("SPY260717P00500000", rejected)

    def test_select_allows_zero_dte_before_cutoff_only(self):
        q, _, _ = self.os.select_contract(self.contracts(), "CALL", 500.0, now=NOW, spot_time_ms=NOW_MS,
                                          allow_0dte=True)
        self.assertEqual(q["symbol"], "SPY260715C00500000")
        late = et(2026, 7, 15, 15, 30)
        late_ms = int(late.timestamp() * 1000)
        rows = [dict(r, quote_time_ms=late_ms - 500) for r in self.contracts()]
        q, _, rejected = self.os.select_contract(rows, "CALL", 500.0, now=late, spot_time_ms=late_ms,
                                                 allow_0dte=True)
        self.assertEqual(q["symbol"], "SPY260717C00502000")
        self.assertEqual(rejected["SPY260715C00500000"], ["zero_dte_after_cutoff"])

    def test_select_rejects_stale_chain(self):
        rows = [dict(r, quote_time_ms=NOW_MS - 15 * 60_000, delay=15) for r in self.contracts()]
        q, gate, rejected = self.os.select_contract(rows, "CALL", 500.0, now=NOW, spot_time_ms=NOW_MS)
        self.assertIsNone(q)
        self.assertIsNone(gate)
        self.assertIn("stale_quote", rejected["SPY260717C00502000"])
        self.assertIn("delayed_quote", rejected["SPY260717C00502000"])

    def test_size_and_plan(self):
        q = self.contracts()[2]
        out = self.os.size_and_plan(q, 2.05, 25_000, risk_pct=0.01, now=NOW, buying_power=10_000)
        # stop 35% of 2.05 = 0.7175, slippage 0.025 -> 74.25/contract; 250 / 74.25 = 3
        self.assertEqual((out["quantity"], out["risk_quantity"]), (3, 3))
        plan = out["exit_plan"]
        self.assertFalse(plan.zero_dte)
        self.assertEqual(plan.time_cutoff, et(2026, 7, 17, 15, 30))
        self.assertAlmostEqual(plan.stop_loss, 2.05 * 0.65)
        capped = self.os.size_and_plan(q, 2.05, 25_000, risk_pct=0.01, now=NOW, buying_power=300)
        self.assertEqual(capped["quantity"], 1)
        broke = self.os.size_and_plan(q, 2.05, 25_000, risk_pct=0.01, now=NOW, buying_power=100)
        self.assertEqual(broke["quantity"], 0)
        tiny = self.os.size_and_plan(q, 2.05, 1_000, risk_pct=0.01, now=NOW, buying_power=10_000)
        self.assertEqual((tiny["quantity"], tiny["risk_quantity"]), (0, 0))

    def test_zero_dte_plan_uses_tighter_exits(self):
        q = self.contracts()[0]
        plan = self.os.size_and_plan(q, 2.0, 25_000, risk_pct=0.01, now=NOW)["exit_plan"]
        self.assertTrue(plan.zero_dte)
        self.assertEqual((plan.stop_loss, plan.take_profit), (1.5, 2.6))
        self.assertEqual(plan.time_cutoff, et(2026, 7, 15, 15, 30))
        decision = self.os.exit_check(plan.to_dict(), {"bid": 2.1, "ask": 2.15}, now=et(2026, 7, 15, 15, 30))
        self.assertEqual(decision["reason"], "zero_dte_flatten")

    def facts(self, **extra):
        account = dict(book="b", cash="25000", value="25000", option_power="25000", positions=[], shares=0)
        return dict(symbol="SPY", sma={"crossover": "up"}, account=account, order_size=1,
                    risk_level="balanced", **extra)

    def fake_chain(self, rows):
        from decimal import Decimal
        fake = types.SimpleNamespace(
            chain=lambda db, symbol, expiry=None, count=5: dict(
                spot=500.0, spot_time=NOW_MS, dates=["2026-07-15", "2026-07-17"],
                contracts=[r for r in rows if (expiry or "2026-07-17") == r["expiry"]]),
            executable=lambda q, side: Decimal(str(q["ask" if side == "BUY" else "bid"])),
            contract=lambda code: {"underlying": code[:3]},
        )
        return mock.patch.object(self.os, "option_chain", fake)

    def test_candidate_returns_sized_order_with_exit_plan(self):
        with self.fake_chain(self.contracts()):
            plan = self.os.candidate(None, self.facts(), now=NOW)
        self.assertEqual((plan["action"], plan["code"], plan["quantity"]), ("buy", "SPY260717C00502000", 3))
        self.assertEqual(plan["limit"], "2.05")
        self.assertEqual(plan["exit_plan"]["time_cutoff"], et(2026, 7, 17, 15, 30).isoformat())
        self.assertTrue(plan["gates"]["ok"])
        with self.fake_chain(self.contracts()):
            zero = self.os.candidate(None, self.facts(allow_0dte=True), now=NOW)
        self.assertEqual(zero["code"], "SPY260715C00500000")
        self.assertTrue(zero["zero_dte"])

    def test_candidate_reports_gate_and_sizing_rejections(self):
        stale = [dict(r, quote_time_ms=NOW_MS - 15 * 60_000) for r in self.contracts()]
        with self.fake_chain(stale):
            plan = self.os.candidate(None, self.facts(), now=NOW)
        self.assertNotIn("action", plan)
        self.assertIn("stale_quote", plan["reason"])
        with self.fake_chain(self.contracts()):
            small = self.os.candidate(None, dict(self.facts(), account=dict(self.facts()["account"], value="1000")),
                                      now=NOW)
        self.assertEqual(small["reason"], "Risk budget is smaller than one contract's stop loss.")
        self.assertEqual(self.os.candidate(None, dict(self.facts(), sma={"crossover": None}), now=NOW),
                         {"reason": "No crossover."})


if __name__ == "__main__":
    unittest.main()
