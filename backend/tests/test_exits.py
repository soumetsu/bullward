"""backend/exits.py: per-horizon exit profiles and the pure bar-by-bar exit evaluator. Deterministic, no I/O."""
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from backend import exits, risk
from backend.exits import ExitAction, ExitProfile, ExitState

T0 = datetime(2026, 12, 15, 16, 0, tzinfo=UTC)   # Tuesday 11:00 ET


def bar(o, h, l, c, minute=0):
    return {"open": o, "high": h, "low": l, "close": c, "time": (T0 + timedelta(minutes=minute)).isoformat()}


def profile(**changes):
    base = dict(horizon="intraday", stop_atr=2.0, target_atr=None, trail_atr=None, breakeven_after_r=None,
                scale_out=(), signal_reversal=False, regime_exit=False, max_hold_bars=None, flatten="none",
                event_exit="none", event_tighten_atr=1.0)
    base.update(changes)
    return ExitProfile(**base)


def opened(p, side="long", entry=100.0, qty=10, atr=1.0):
    return exits.open_state(p, side, entry, qty, atr)


def kinds(actions):
    return [(a.kind, a.reason) for a in actions]


class ProfileValidationTests(unittest.TestCase):
    def test_rejects_nonsense(self):
        bad = [
            dict(stop_atr=-1), dict(stop_atr=0), dict(stop_atr=math.nan), dict(stop_atr=math.inf),
            dict(stop_atr=True), dict(stop_atr="x"), dict(target_atr=-0.5), dict(trail_atr=0),
            dict(breakeven_after_r=math.nan), dict(event_tighten_atr=0), dict(scale_out=((1.0, 1.5),)),
            dict(scale_out=((1.0, 0.6), (2.0, 0.6))), dict(scale_out=((2.0, 0.3), (1.0, 0.3))),
            dict(scale_out=((1.0, 0.0),)), dict(scale_out=((-1.0, 0.5),)), dict(max_hold_bars=0),
            dict(max_hold_bars=2.5), dict(max_hold_bars=True), dict(flatten="eod"), dict(event_exit="panic"),
            dict(horizon="weekly"), dict(gap_policy="fill_at_stop"), dict(signal_reversal=1),
        ]
        for change in bad:
            with self.subTest(change=change), self.assertRaises(ValueError):
                profile(**change)

    def test_valid_profile_round_trips_and_is_frozen(self):
        p = profile(target_atr=3, trail_atr=2.5, breakeven_after_r=1, scale_out=[[1, 0.25], [2, 0.25]],
                    max_hold_bars=10, flatten="session_close", event_exit="tighten")
        self.assertEqual(p.scale_out, ((1.0, 0.25), (2.0, 0.25)))
        data = json.loads(json.dumps(p.to_dict()))
        self.assertEqual(ExitProfile.from_dict(data), p)
        self.assertEqual(ExitProfile.from_dict(json.dumps(data)), p)
        self.assertIs(p.validated(), p)
        with self.assertRaises(FrozenInstanceError):
            p.stop_atr = 9

    def test_from_dict_rejects_unknown_and_invalid(self):
        data = exits.default_profile("scalp").to_dict()
        with self.assertRaises(ValueError):
            ExitProfile.from_dict(dict(data, surprise=1))
        with self.assertRaises(ValueError):
            ExitProfile.from_dict(dict(data, stop_atr=-2))
        with self.assertRaises(ValueError):
            ExitProfile.from_dict([1, 2])

    def test_scale_out_fractions_may_sum_to_exactly_one(self):
        p = profile(scale_out=((1, 0.5), (2, 0.5)))
        self.assertEqual(sum(f for _, f in p.scale_out), 1.0)


class DefaultsAndGridTests(unittest.TestCase):
    def test_defaults_match_horizon_character(self):
        scalp, intraday, swing = (exits.default_profile(h) for h in exits.HORIZONS)
        self.assertLess(scalp.stop_atr, intraday.stop_atr)
        self.assertLess(intraday.stop_atr, swing.stop_atr)
        self.assertIsNotNone(scalp.target_atr)
        self.assertIsNotNone(scalp.max_hold_bars)
        self.assertEqual(scalp.flatten, "session_close")
        self.assertIsNotNone(intraday.trail_atr)
        self.assertIsNotNone(intraday.breakeven_after_r)
        self.assertTrue(intraday.signal_reversal)
        self.assertEqual(intraday.flatten, "session_close")
        self.assertIsNotNone(swing.trail_atr)
        self.assertTrue(swing.scale_out)
        self.assertEqual(swing.flatten, "none")
        self.assertEqual(swing.event_exit, "tighten")
        self.assertEqual(swing.gap_policy, "fill_at_open")
        with self.assertRaises(ValueError):
            exits.default_profile("weekly")

    def test_grid_is_bounded_distinct_valid_and_starts_with_default(self):
        for horizon in exits.HORIZONS:
            grid = exits.profile_grid(horizon)
            with self.subTest(horizon=horizon):
                self.assertLessEqual(len(grid), exits.MAX_GRID)
                self.assertGreaterEqual(len(grid), 8)
                self.assertEqual(grid[0], exits.default_profile(horizon))
                self.assertEqual(len(set(grid)), len(grid))
                self.assertTrue(all(p.horizon == horizon and p.validated() is p for p in grid))

    def test_horizon_intervals(self):
        self.assertEqual(exits.HORIZON_INTERVALS, {"scalp": ("1m", "5m"), "intraday": ("15m", "1h"),
                                                   "swing": ("1d",)})
        self.assertEqual(exits.horizon_for_interval("5m"), "scalp")
        self.assertEqual(exits.horizon_for_interval("1h"), "intraday")
        self.assertEqual(exits.horizon_for_interval("1d"), "swing")
        self.assertIsNone(exits.horizon_for_interval("3m"))


class OpenStateTests(unittest.TestCase):
    def test_long_and_short_initial_stop_share_risk_atr_distance(self):
        p = profile(stop_atr=1.5, target_atr=3)
        long = opened(p, "long", 100, 10, 2.0)
        self.assertAlmostEqual(long.stop, 100 - risk.atr_stop_distance(2.0, 1.5))
        self.assertAlmostEqual(long.initial_risk_per_unit, 3.0)
        self.assertAlmostEqual(long.target, 106.0)
        self.assertEqual((long.remaining_quantity, long.high_water, long.bars_held), (10, 100, 0))
        short = opened(p, "short", 100, 10, 2.0)
        self.assertAlmostEqual(short.stop, 103.0)
        self.assertAlmostEqual(short.target, 94.0)

    def test_rejects_missing_atr_and_bad_side(self):
        with self.assertRaises(ValueError):
            opened(profile(), atr=0)
        with self.assertRaises(ValueError):
            opened(profile(), atr=None)
        with self.assertRaises(ValueError):
            opened(profile(stop_atr=60), atr=2)      # stop would be below zero
        with self.assertRaises(ValueError):
            opened(profile(), side="flat")


class StopTests(unittest.TestCase):
    def test_long_stop_boundary(self):
        p = profile()
        s = opened(p)                                       # stop 98
        self.assertEqual(kinds(exits.evaluate(p, s, bar(99, 99.5, 98.01, 99))), [("hold", None)])
        [action] = exits.evaluate(p, s, bar(99, 99.5, 98.0, 99))
        self.assertEqual((action.kind, action.reason, action.price, action.quantity), ("exit", "stop_loss", 98.0, 10))

    def test_short_stop_boundary(self):
        p = profile()
        s = opened(p, "short")                              # stop 102
        self.assertEqual(kinds(exits.evaluate(p, s, bar(101, 101.99, 100, 101))), [("hold", None)])
        [action] = exits.evaluate(p, s, bar(101, 102.0, 100, 101))
        self.assertEqual((action.reason, action.price), ("stop_loss", 102.0))

    def test_gap_through_stop_fills_at_open_never_at_stop(self):
        p = profile()
        [long] = exits.evaluate(p, opened(p), bar(95.0, 97, 94, 96))
        self.assertEqual((long.reason, long.price), ("stop_loss", 95.0))
        [short] = exits.evaluate(p, opened(p, "short"), bar(105.0, 106, 104, 105))
        self.assertEqual((short.reason, short.price), ("stop_loss", 105.0))

    def test_stop_wins_when_one_bar_touches_stop_and_target(self):
        p = profile(target_atr=2)
        [long] = exits.evaluate(p, opened(p), bar(100, 102.5, 97.5, 101))
        self.assertEqual((long.reason, long.price), ("stop_loss", 98.0))
        [short] = exits.evaluate(p, opened(p, "short"), bar(100, 102.5, 97.5, 99))
        self.assertEqual((short.reason, short.price), ("stop_loss", 102.0))

    def test_stop_wins_over_scale_out_in_same_bar(self):
        p = profile(scale_out=((1.0, 0.5),))
        actions = exits.evaluate(p, opened(p), bar(100, 102.5, 97.0, 100))
        self.assertEqual(kinds(actions), [("exit", "stop_loss")])
        self.assertEqual(actions[0].quantity, 10)


class TargetTests(unittest.TestCase):
    def test_take_profit_boundary_both_sides(self):
        p = profile(target_atr=3)
        s = opened(p)
        self.assertEqual(kinds(exits.evaluate(p, s, bar(100, 102.99, 99, 102))), [("hold", None)])
        [hit] = exits.evaluate(p, s, bar(100, 103.0, 99, 102))
        self.assertEqual((hit.reason, hit.price, hit.quantity), ("take_profit", 103.0, 10))
        short = opened(p, "short")
        self.assertEqual(kinds(exits.evaluate(p, short, bar(100, 101, 97.01, 98))), [("hold", None)])
        [hit] = exits.evaluate(p, short, bar(100, 101, 97.0, 98))
        self.assertEqual((hit.reason, hit.price), ("take_profit", 97.0))

    def test_favourable_gap_fills_at_target_conservatively(self):
        p = profile(target_atr=3)
        [hit] = exits.evaluate(p, opened(p), bar(105, 106, 104.5, 105))
        self.assertEqual(hit.price, 103.0)


class BreakEvenTests(unittest.TestCase):
    def test_sequence_moves_stop_next_bar_then_exits_at_break_even(self):
        p = profile(breakeven_after_r=1.0)
        s = opened(p)                                   # risk 2, stop 98
        ctx = {"cost_allowance_per_unit": 0.05}
        # +0.99R: nothing moves.
        actions, s = exits.step(p, s, bar(100, 101.98, 99.5, 101), ctx)
        self.assertEqual(kinds(actions), [("hold", None)])
        self.assertEqual(s.stop, 98.0)
        # +1R high, low dips to 99.9: the same bar's low is never tested against the new stop.
        actions, s = exits.step(p, s, bar(101, 102.0, 99.9, 101), ctx)
        self.assertEqual(kinds(actions), [("move_stop", "break_even_stop")])
        self.assertEqual(actions[0].new_stop, 100.05)
        self.assertTrue(s.breakeven_done)
        self.assertEqual((s.stop, s.stop_reason, s.bars_held, s.high_water), (100.05, "break_even_stop", 2, 102.0))
        # Further bars do not move it again.
        actions, s2 = exits.step(p, s, bar(101, 102.5, 100.5, 102), ctx)
        self.assertEqual(kinds(actions), [("hold", None)])
        # Next touch exits at the break-even stop with the break-even reason.
        [action] = exits.evaluate(p, s, bar(101, 101, 100.0, 100.2), ctx)
        self.assertEqual((action.reason, action.price), ("break_even_stop", 100.05))

    def test_short_break_even(self):
        p = profile(breakeven_after_r=1.0)
        s = opened(p, "short")
        actions, s = exits.step(p, s, bar(100, 100.5, 98.0, 99), {"cost_allowance_per_unit": 0.1})
        self.assertEqual(actions[0].new_stop, 99.9)
        [action] = exits.evaluate(p, s, bar(99, 99.95, 98.5, 99.5))
        self.assertEqual((action.reason, action.price), ("break_even_stop", 99.9))

    def test_break_even_is_not_placed_through_the_close(self):
        p = profile(breakeven_after_r=1.0)
        actions, s = exits.step(p, opened(p), bar(100, 102.2, 99.0, 99.5))   # closes below entry
        self.assertEqual(kinds(actions), [("hold", None)])
        self.assertFalse(s.breakeven_done)
        self.assertEqual(s.stop, 98.0)
        actions, s = exits.step(p, s, bar(99.5, 101, 99.4, 100.8))            # retried once valid
        self.assertEqual(kinds(actions), [("move_stop", "break_even_stop")])

    def test_tighter_trail_supersedes_break_even_but_marks_it_done(self):
        p = profile(breakeven_after_r=1.0, trail_atr=1.0)
        actions, s = exits.step(p, opened(p), bar(100, 104, 100.5, 103.5), {"atr": 1.0})
        self.assertEqual(kinds(actions), [("move_stop", "break_even_stop"), ("move_stop", "trailing_stop")])
        self.assertTrue(s.breakeven_done)
        self.assertEqual((s.stop, s.stop_reason), (103.0, "trailing_stop"))


class TrailingTests(unittest.TestCase):
    def test_long_trail_ratchets_and_never_loosens(self):
        p = profile(trail_atr=1.5)
        s = opened(p)
        ctx = {"atr": 1.0}
        _, s = exits.step(p, s, bar(100, 101, 99.5, 100.8), ctx)     # 101 - 1.5 = 99.5
        self.assertEqual((s.stop, s.stop_reason), (99.5, "trailing_stop"))
        _, s = exits.step(p, s, bar(100.8, 103, 100.6, 102.5), ctx)
        self.assertEqual(s.stop, 101.5)
        actions, s = exits.step(p, s, bar(102.5, 102.6, 101.6, 102), {"atr": 0.5})   # would be 102.5 > close
        self.assertEqual(s.stop, 101.5)
        actions, s = exits.step(p, s, bar(102, 102.2, 101.8, 102), {"atr": 3.0})     # wider ATR never loosens
        self.assertEqual(s.stop, 101.5)
        [action] = exits.evaluate(p, s, bar(102, 102, 101.5, 101.7), ctx)
        self.assertEqual((action.reason, action.price), ("trailing_stop", 101.5))

    def test_short_trail(self):
        p = profile(trail_atr=1.0)
        s = opened(p, "short")
        _, s = exits.step(p, s, bar(100, 100.2, 97.0, 97.5), {"atr": 1.0})
        self.assertEqual(s.stop, 98.0)
        self.assertEqual(s.high_water, 97.0)
        [action] = exits.evaluate(p, s, bar(97.5, 98.2, 97.2, 98), {"atr": 1.0})
        self.assertEqual((action.reason, action.price), ("trailing_stop", 98.0))


class ScaleOutTests(unittest.TestCase):
    def test_partial_quantities_sum_exactly_and_remainder_trails(self):
        p = profile(scale_out=((1.0, 1 / 3), (2.0, 1 / 3)), trail_atr=3.0)
        s = opened(p, qty=10)                                  # risk 2: levels 102, 104
        actions, s = exits.step(p, s, bar(100, 102.0, 99.5, 101.5), {"atr": 1.0})
        self.assertEqual(kinds(actions)[0], ("reduce", "scale_out"))
        self.assertEqual((actions[0].quantity, actions[0].price), (3, 102.0))
        self.assertEqual((s.remaining_quantity, s.scaled_levels_done), (7, 1))
        actions, s = exits.step(p, s, bar(101.5, 104.5, 101.0, 104), {"atr": 1.0})
        self.assertEqual((actions[0].quantity, actions[0].price), (3, 104.0))
        self.assertEqual((s.remaining_quantity, s.scaled_levels_done), (4, 2))
        self.assertEqual(s.stop, 101.5)                        # remainder keeps trailing (104.5 - 3)
        [last] = exits.evaluate(p, s, bar(104, 104, 101.0, 101.2), {"atr": 1.0})
        self.assertEqual((last.kind, last.quantity), ("exit", 4))
        self.assertEqual(3 + 3 + last.quantity, 10)

    def test_two_levels_in_one_bar_and_full_fraction_becomes_exit(self):
        p = profile(scale_out=((1.0, 0.5), (2.0, 0.5)))
        actions = exits.evaluate(p, opened(p, qty=9), bar(100, 105, 99.5, 104))
        self.assertEqual(kinds(actions), [("reduce", "scale_out"), ("exit", "scale_out")])
        self.assertEqual([a.quantity for a in actions], [4, 5])
        _, after = exits.step(p, opened(p, qty=9), bar(100, 105, 99.5, 104))
        self.assertEqual((after.remaining_quantity, after.scaled_levels_done), (0, 2))

    def test_short_scale_out_and_fractional_quantity(self):
        p = profile(scale_out=((1.0, 0.5),))
        actions, s = exits.step(p, opened(p, "short", qty=0.75), bar(100, 100.5, 97.9, 98.5))
        self.assertEqual((actions[0].price, actions[0].quantity), (98.0, 0.375))
        self.assertEqual(s.remaining_quantity, 0.375)

    def test_tiny_quantity_floors_to_zero_without_negative_remaining(self):
        p = profile(scale_out=((1.0, 0.25),))
        actions, s = exits.step(p, opened(p, qty=1), bar(100, 103, 99.5, 102))
        self.assertEqual(actions[0].quantity, 0)
        self.assertEqual(s.remaining_quantity, 1)

    def test_apply_actions_refuses_negative_remaining(self):
        p = profile()
        with self.assertRaises(ValueError):
            exits.apply_actions(p, opened(p, qty=2), bar(100, 100, 100, 100),
                                [ExitAction("reduce", "scale_out", 100, 0.5, 3)])

    def test_flat_state_holds(self):
        p = profile()
        self.assertEqual(kinds(exits.evaluate(p, replace(opened(p), remaining_quantity=0), bar(90, 90, 80, 85))),
                         [("hold", None)])


class CloseOfBarExitTests(unittest.TestCase):
    def test_signal_reversal_both_sides_and_disabled(self):
        on = profile(signal_reversal=True)
        for side in ("long", "short"):
            [action] = exits.evaluate(on, opened(on, side), bar(100, 100.5, 99.5, 100.2), {"signal_flipped": True})
            self.assertEqual((action.reason, action.price), ("signal_reversal", 100.2))
        off = profile()
        self.assertEqual(kinds(exits.evaluate(off, opened(off), bar(100, 100.5, 99.5, 100.2), {"signal_flipped": True})),
                         [("hold", None)])

    def test_regime_exit_from_flag_or_adx_threshold(self):
        p = profile(regime_exit=True)
        s = opened(p)
        self.assertEqual(exits.evaluate(p, s, bar(100, 101, 99, 100), {"regime_ok": False})[0].reason, "regime_exit")
        self.assertEqual(exits.evaluate(p, s, bar(100, 101, 99, 100), {"adx": 19.9, "adx_min": 20})[0].reason,
                         "regime_exit")
        self.assertEqual(kinds(exits.evaluate(p, s, bar(100, 101, 99, 100), {"adx": 20, "adx_min": 20})),
                         [("hold", None)])
        self.assertEqual(kinds(exits.evaluate(p, s, bar(100, 101, 99, 100), {"regime_ok": None})), [("hold", None)])
        off = profile()
        self.assertEqual(kinds(exits.evaluate(off, opened(off), bar(100, 101, 99, 100), {"regime_ok": False})),
                         [("hold", None)])

    def test_max_hold_boundary(self):
        p = profile(max_hold_bars=3)
        s = opened(p)
        for _ in range(2):
            actions, s = exits.step(p, s, bar(100, 100.5, 99.5, 100))
            self.assertEqual(kinds(actions), [("hold", None)])
        [action] = exits.evaluate(p, s, bar(100, 100.5, 99.5, 100.3))
        self.assertEqual((action.reason, action.price), ("max_hold", 100.3))

    def test_session_flatten_and_time_cutoff(self):
        close = T0 + timedelta(hours=4, minutes=55)
        p = profile(flatten="session_close")
        s = opened(p)
        early = {"now": close - timedelta(minutes=1), "session_close": close}
        self.assertEqual(kinds(exits.evaluate(p, s, bar(100, 101, 99, 100), early)), [("hold", None)])
        [action] = exits.evaluate(p, s, bar(100, 101, 99, 100.4), {"now": close, "session_close": close})
        self.assertEqual((action.reason, action.price), ("session_flatten", 100.4))
        none = profile(flatten="none")
        self.assertEqual(kinds(exits.evaluate(none, opened(none), bar(100, 101, 99, 100),
                                              {"now": close, "session_close": close})), [("hold", None)])
        [cut] = exits.evaluate(none, opened(none), bar(100, 101, 99, 100), {"now": close, "time_cutoff": close})
        self.assertEqual(cut.reason, "time_cutoff")

    def test_zero_dte_flatten_from_1530_et(self):
        p = profile(flatten="zero_dte")
        s = opened(p)
        before = datetime(2026, 12, 15, 20, 29, 59, tzinfo=UTC)   # 15:29:59 ET
        self.assertEqual(kinds(exits.evaluate(p, s, bar(100, 101, 99, 100), {"now": before})), [("hold", None)])
        [action] = exits.evaluate(p, s, bar(100, 101, 99, 100), {"now": before + timedelta(seconds=1)})
        self.assertEqual(action.reason, "zero_dte_flatten")

    def test_stop_beats_close_of_bar_exits(self):
        p = profile(signal_reversal=True, flatten="session_close")
        [action] = exits.evaluate(p, opened(p), bar(100, 100, 97, 99),
                                  {"signal_flipped": True, "now": T0, "session_close": T0})
        self.assertEqual(action.reason, "stop_loss")


class EventExitTests(unittest.TestCase):
    def test_event_flatten_and_tighten_policies(self):
        flat = profile(event_exit="flatten")
        [action] = exits.evaluate(flat, opened(flat), bar(100, 101, 99, 100.5), {"event": "flatten", "atr": 1})
        self.assertEqual((action.reason, action.price), ("event_flatten", 100.5))
        # News-only (tighten) under a flatten policy tightens instead of exiting.
        actions = exits.evaluate(flat, opened(flat), bar(100, 101, 99, 100.5), {"event": "tighten", "atr": 1})
        self.assertEqual(kinds(actions), [("move_stop", "event_tighten")])
        self.assertEqual(actions[0].new_stop, 99.5)
        tight = profile(event_exit="tighten", event_tighten_atr=0.5)
        actions, s = exits.step(tight, opened(tight), bar(100, 101, 99, 100.5), {"event": "flatten", "atr": 1})
        self.assertEqual(kinds(actions), [("move_stop", "event_tighten")])
        self.assertEqual((s.stop, s.stop_reason), (100.0, "event_tighten"))
        short = exits.evaluate(tight, opened(tight, "short"), bar(100, 101, 99, 99.5), {"event": "tighten", "atr": 1})
        self.assertEqual(short[0].new_stop, 100.0)
        ignore = profile(event_exit="none")
        self.assertEqual(kinds(exits.evaluate(ignore, opened(ignore), bar(100, 101, 99, 100.5),
                                              {"event": "flatten", "atr": 1})), [("hold", None)])
        with self.assertRaises(ValueError):
            exits.evaluate(ignore, opened(ignore), bar(100, 101, 99, 100), {"event": "maybe"})

    def test_event_state_windows_symbols_and_news(self):
        calendar = exits.normalize_calendar([
            {"start": "2026-12-16T18:30:00Z", "end": "2026-12-16T19:30:00Z", "kind": "scheduled", "label": "FOMC"},
            {"start": "2026-12-17T20:00:00+00:00", "end": "2026-12-18T15:00:00+00:00", "kind": "earnings",
             "symbol": "nvda"},
        ])
        fomc = datetime(2026, 12, 16, 18, 30, tzinfo=UTC)
        self.assertEqual(exits.event_state(fomc - timedelta(seconds=1), "SPY", calendar), "none")
        self.assertEqual(exits.event_state(fomc, "SPY", calendar), "flatten")
        self.assertEqual(exits.event_state(fomc + timedelta(hours=1), "AAPL", calendar), "flatten")
        self.assertEqual(exits.event_state(fomc + timedelta(hours=1, seconds=1), "AAPL", calendar), "none")
        earnings = datetime(2026, 12, 18, 14, 0, tzinfo=UTC)
        self.assertEqual(exits.event_state(earnings, "NVDA", calendar), "flatten")
        self.assertEqual(exits.event_state(earnings, "AAPL", calendar), "none")
        self.assertEqual(exits.event_state(earnings, "AAPL", calendar, news_material=True), "tighten")
        self.assertEqual(exits.event_state(earnings, "AAPL", [], news_material=False), "none")

    def test_calendar_loading_defaults_empty_and_validates(self):
        self.assertEqual(exits.load_event_calendar(environ={}), [])
        self.assertEqual(exits.load_event_calendar({"events": []}), [])
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            path = Path(folder) / "events.json"
            path.write_text(json.dumps({"events": [{"start": "2026-12-16T18:30:00Z", "end": "2026-12-16T19:00:00Z",
                                                    "kind": "scheduled", "symbol": "*", "label": "CPI"}]}))
            [event] = exits.load_event_calendar(environ={exits.EVENT_CALENDAR_ENV: str(path)})
            self.assertEqual((event["kind"], event["symbol"], event["label"]), ("scheduled", "*", "CPI"))
        for bad in ([{"start": "2026-12-16T18:30:00", "end": "2026-12-16T19:00:00Z", "kind": "scheduled"}],
                    [{"start": "2026-12-16T19:30:00Z", "end": "2026-12-16T19:00:00Z", "kind": "scheduled"}],
                    [{"start": "2026-12-16T18:30:00Z", "end": "2026-12-16T19:00:00Z", "kind": "rumour"}],
                    ["junk"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                exits.normalize_calendar(bad)


class DeterminismTests(unittest.TestCase):
    def test_same_inputs_same_actions_and_no_state_mutation(self):
        p = exits.default_profile("swing")
        s = opened(p, qty=20, atr=2)
        ctx = {"atr": 2.0, "event": "tighten", "now": T0}
        first = exits.evaluate(p, s, bar(100, 111, 99, 110), ctx)
        second = exits.evaluate(p.to_dict(), s.to_dict(), bar(100, 111, 99, 110), dict(ctx))
        self.assertEqual(first, second)
        self.assertEqual(s, opened(p, qty=20, atr=2))

    def test_evaluate_returns_hold_alone_or_ends_with_single_exit(self):
        p = profile(scale_out=((1.0, 0.3), (1.5, 0.3)), target_atr=4, trail_atr=1, breakeven_after_r=0.5,
                    signal_reversal=True)
        s = opened(p, qty=17)
        for b in (bar(100, 103.5, 99.5, 103), bar(103, 109, 102.6, 108), bar(108, 108.5, 102, 102.4)):
            actions, s = exits.step(p, s, b, {"atr": 1.0})
            exits_ = [a for a in actions if a.kind == "exit"]
            self.assertLessEqual(len(exits_), 1)
            if exits_:
                self.assertIs(actions[-1], exits_[0])
            if any(a.kind == "hold" for a in actions):
                self.assertEqual(len(actions), 1)
            self.assertGreaterEqual(s.remaining_quantity, 0)


if __name__ == "__main__":
    unittest.main()
