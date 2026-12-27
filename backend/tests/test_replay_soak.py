"""Deterministic replay/soak harness (backend/replay_soak.py): scenario builders, invariants on the REAL entry and
exit engines, planted violations proving each check bites, determinism, restart, and a small soak.

No network, no model calls, no threads: the harness drives the synchronous engine seams with a simulated clock.

ENGINE DEFECTS the harness found, fixed in Wave 8 and now enforced with no allowance (every scenario must pass
every invariant):

* ``no_entry_after_flatten``: entries were opened after the run profile's flatten time. Entries now stop
  ``ENTRY_CUTOFF_LEAD`` (5 minutes) before it (15:50 ET for session_close, 15:25 ET for zero_dte), with a visible
  ``no_order`` job reason; the checker enforces the same 5-minute lead.
* ``no_stale_price_exit`` (late print): a completed 1m bar holding a print delivered minutes late drove a stop. Such
  a bar is now consumed without acting on its prices.
* ``no_double_sell`` / ``position_reconciliation`` (error position): a strategy SELL sold an ``error`` position's
  shares outside the exit engine. Error positions are now owned by the exit engine (SELL refused, no new entry on
  the symbol) and retried every ``ERROR_RETRY_SECONDS``; ``exit_failure_handled`` checks the retry.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
import io
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from backend import bar_reads, costs, exits, option_chain, paper, paper_automation, replay_soak, risk
from backend.observations import initialize_database
from backend.replay_soak import (
    DEFAULT_SCENARIOS, INVARIANTS, InvariantChecker, MinuteBar, PassContext, Quote, SimClock, Tick,
    build_scenario, check_swing_admission, run_replay, run_scenario, run_soak, soak_plan,
)
from scripts import run_replay_soak

SCRATCH = Path(".bullward-local") / "tmp"


@lru_cache(maxsize=None)
def replay(name: str, seed: int, horizon: str | None = None, symbol: str = "AAPL"):
    """Each scenario runs once per test session; results are read-only."""
    return run_scenario(name, seed, symbol=symbol, horizon=horizon)


def morning(name: str, seed: int, horizon: str = "scalp", minutes: int = 45):
    """The scenario cut ``minutes`` after the run starts: planted violations that act in the morning session
    need no afternoon (keeps the suite fast; the full days are covered above)."""
    scenario = build_scenario(name, seed, "AAPL", horizon)
    cut = scenario.start_at + timedelta(minutes=minutes)
    bars = tuple(bar for bar in scenario.bars if bar.time < cut)
    return run_replay(replace(scenario, bars=bars, end_at=cut + timedelta(minutes=2),
                              restarts=tuple(t for t in scenario.restarts if t < cut)))


def names(result) -> set[str]:
    return {failure.name for failure in result.failures}


def events(result, kind="pass"):
    return [event for event in result.events if event["event"] == kind]


def engine_items(result):
    return [item for event in events(result) for item in event.get("engine", [])]


def sold_at(price, symbol="AAPL") -> Decimal:
    """What a market sell on this print receives: the print less the modeled half-spread and slippage."""
    return Decimal(str(price)) - Decimal(str(round(costs.fill_friction(symbol, float(price)), 6)))


class HarnessCase(unittest.TestCase):
    def assertInvariantsHold(self, result):
        self.assertEqual(result.failures, [], f"reproduce: {result.reproduction()}")
        self.assertEqual(result.missing, (), "scenario behaviour was not exercised")
        for name in INVARIANTS:
            if name not in ("restart_preserves",):
                self.assertGreater(result.invariant_passes[name] + sum(f.name == name for f in result.failures), 0,
                                   name)


# --- builders, data model, clock -----------------------------------------------------------------------------

class ScenarioBuilderTests(unittest.TestCase):
    def test_every_scenario_is_seeded_deterministic_and_well_formed(self):
        for name in DEFAULT_SCENARIOS:
            for horizon in replay_soak.SCENARIO_HORIZONS[name]:
                with self.subTest(name=name, horizon=horizon):
                    first = build_scenario(name, 17, "MSFT", horizon)
                    self.assertEqual(first, build_scenario(name, 17, "MSFT", horizon))
                    self.assertNotEqual(first.bars, build_scenario(name, 18, "MSFT", horizon).bars)
                    self.assertEqual((first.name, first.seed, first.symbol, first.horizon), (name, 17, "MSFT", horizon))
                    times = [bar.time for bar in first.bars]
                    self.assertEqual(times, sorted(set(times)))
                    self.assertTrue(any(bar.time >= first.start_at for bar in first.bars))
                    self.assertLess(first.start_at, first.end_at)

    def test_full_bar_prints_open_twice_and_orders_extremes_by_direction(self):
        at = datetime(2026, 12, 15, 15, 0, tzinfo=UTC)
        up = MinuteBar(at, 10.0, 10.5, 9.8, 10.4).ticks()
        self.assertEqual([(t.kind, t.price) for t in up],
                         [("open", 10.0), ("open2", 10.0), ("low", 9.8), ("high", 10.5), ("close", 10.4)])
        down = MinuteBar(at, 10.0, 10.5, 9.8, 9.9).ticks()
        self.assertEqual([t.kind for t in down], ["open", "open2", "high", "low", "close"])
        self.assertTrue(all(at < t.time < at + timedelta(minutes=1) for t in up))
        with self.assertRaises(ValueError):
            MinuteBar(at, 10.0, 9.9, 9.8, 10.4)
        with self.assertRaises(ValueError):
            MinuteBar(at.replace(tzinfo=None), 10.0, 10.5, 9.8, 10.4)

    def test_gap_moves_the_price_level(self):
        scenario = build_scenario("gap_down_stop", 3, "AAPL", "scalp")
        gap = next(b for a, b in zip(scenario.bars, scenario.bars[1:]) if b.time - a.time > timedelta(minutes=5))
        before = scenario.bars[scenario.bars.index(gap) - 1]
        self.assertLess(gap.open, before.close * 0.97)
        self.assertLess(max(b.high for b in scenario.bars[scenario.bars.index(gap):][:5]), before.close)

    def test_quote_keeps_level1_fields_and_restates_the_live_rule(self):
        now = datetime(2026, 12, 15, 15, 0, tzinfo=UTC)
        quote = Quote(now, 99.0, 101.0, 100.0, 12, 9, False, "Schwab")
        level1 = quote.to_level1()
        self.assertEqual({k: level1[k] for k in ("bid", "ask", "bid_size", "ask_size", "last")},
                         {"bid": 99.0, "ask": 101.0, "bid_size": 12, "ask_size": 9, "last": 100.0})
        self.assertEqual(level1["quote_time_ms"], int(now.timestamp() * 1000))
        self.assertAlmostEqual(quote.spread_pct, 0.02)
        self.assertTrue(quote.is_live(now + timedelta(seconds=59)))
        self.assertFalse(quote.is_live(now + timedelta(seconds=61)))
        self.assertFalse(replace(quote, delayed=True).is_live(now))
        self.assertFalse(replace(quote, source=replay_soak.SANDBOX_SOURCE).is_live(now))
        self.assertTrue(paper_automation._live_option_quote(level1, now))
        self.assertFalse(paper_automation._live_option_quote(replace(quote, delayed=True).to_level1(), now))

    def test_sim_clock_is_monotonic_and_patched_datetime_keeps_isinstance(self):
        now = datetime(2026, 12, 15, 15, 0, tzinfo=UTC)
        clock = SimClock(now)
        self.assertEqual(clock.advance(seconds=2), now + timedelta(seconds=2))
        with self.assertRaises(ValueError):
            clock.set(now)
        fake = clock.datetime_type()
        self.assertEqual(fake.now(UTC), now + timedelta(seconds=2))
        self.assertIsInstance(now, fake)            # patched modules keep isinstance(value, datetime) working

    def test_unknown_scenario_horizon_or_symbol_is_refused(self):
        with self.assertRaises(ValueError):
            build_scenario("nope", 1)
        with self.assertRaises(ValueError):
            build_scenario("multi_day_swing", 1, "AAPL", "scalp")
        with self.assertRaises(ValueError):
            build_scenario("chop", 1, "GME", "scalp")


# --- real-engine scenarios -------------------------------------------------------------------------------------

class TrendAndChopTests(HarnessCase):
    def test_scalp_trend_day_round_trips_with_every_invariant(self):
        result = replay("normal_trend", 3, "scalp")
        self.assertInvariantsHold(result)
        self.assertGreaterEqual(result.stats["entries"], 2)
        self.assertGreaterEqual(result.stats["exits"], 2)
        self.assertEqual(result.stats["fees"], "0")     # the local paper venue charges no fees; slippage is reported
        reasons = {item[1] for item in engine_items(result) if len(item) == 3}
        self.assertTrue(reasons & replay_soak.PRICE_EXIT_REASONS)

    def test_intraday_trend_day_uses_15m_candles(self):
        result = replay("normal_trend", 3, "intraday")
        self.assertInvariantsHold(result)
        [started] = events(result, "run_started")
        self.assertEqual((started["horizon"], started["interval"]), ("intraday", "15m"))
        candles = [entry[0] for event in events(result) for entry in event.get("entries", [])]
        self.assertTrue(candles)
        self.assertTrue(all(candle[14:16] in ("00", "15", "30", "45") for candle in candles))

    def test_chop_churn_never_double_sells_or_stacks_exits(self):
        result = replay("chop", 3, "scalp")
        self.assertInvariantsHold(result)
        self.assertGreaterEqual(result.stats["entries"], 3)
        # A stop is never followed by an immediate re-entry: each new buy waits out the cooldown.
        fills = [(datetime.fromisoformat(e["t"]), f[1]) for e in events(result) for f in e.get("fills", [])]
        waits = [at - before for (before, side), (at, next_side) in zip(fills, fills[1:])
                 if (side, next_side) == ("sell", "buy")]
        self.assertGreaterEqual(len(waits), 2)
        self.assertGreaterEqual(min(waits), risk.REENTRY_COOLDOWN)
        for name in ("no_double_sell", "single_exit_in_flight", "position_reconciliation", "cash_conservation",
                     "fill_at_next_print"):
            self.assertNotIn(name, names(result))
            self.assertGreater(result.invariant_passes[name], 100)


class GapTests(HarnessCase):
    def test_gap_down_through_the_stop_fills_at_the_reopening_print(self):
        for horizon in ("scalp", "intraday"):
            with self.subTest(horizon=horizon):
                result = replay("gap_down_stop", 3, horizon)
                self.assertInvariantsHold(result)
                self.assertEqual(result.stats["gap_stops"], 1)
                self.assertGreater(result.invariant_passes["gap_stop_at_open"], 0)
                scenario = build_scenario("gap_down_stop", 3, "AAPL", horizon)
                gap = next(b for a, b in zip(scenario.bars, scenario.bars[1:]) if b.time - a.time > timedelta(minutes=5))
                fills = [fill for event in events(result) for fill in event.get("fills", []) if fill[1] == "sell"]
                self.assertIn(sold_at(gap.open), [Decimal(fill[3]) for fill in fills])

    def test_gap_up_take_profit_fills_at_the_market_not_the_target(self):
        result = replay("gap_up", 3, "scalp")
        self.assertInvariantsHold(result)
        routed = [e for e in events(result) if any(item[1] == "take_profit" for item in e.get("engine", []))]
        self.assertTrue(routed)
        self.assertEqual(routed[0]["last"][0], "open")          # triggered by the gap's opening print
        fill = next(f for e in events(result) for f in e.get("fills", [])
                    if f[1] == "sell" and e["t"] > routed[0]["t"])
        self.assertEqual(Decimal(fill[3]), sold_at(routed[0]["last"][1]))


class RestartTests(HarnessCase):
    def test_restart_mid_position_and_with_an_exit_pending_preserves_state(self):
        result = replay("gap_down_stop", 3, "scalp")
        restarts = events(result, "restart")
        self.assertEqual([r["label"] for r in restarts], ["restart", "restart_pending_exit"])
        self.assertTrue(all(r["preserved"] for r in restarts))
        self.assertTrue(restarts[0]["open"])                     # a position was open across the first restart
        self.assertTrue(restarts[1]["pending_exits"])            # and an exit order was in flight at the second
        self.assertEqual(result.invariant_passes["restart_preserves"], 2)
        # The pending exit filled exactly once after the restart; no second exit was routed before that fill.
        pending = restarts[1]["pending_exits"][0]
        after = [e for e in result.events[result.events.index(restarts[1]) + 1:] if e["event"] == "pass"]
        fills = [f[0] for e in after for f in e.get("fills", [])]
        self.assertEqual(fills.count(pending), 1)
        filled_at = next(e["t"] for e in after if pending in [f[0] for f in e.get("fills", [])])
        resent = [o for e in after if e["t"] <= filled_at for o in e.get("orders", []) if o[1] == "sell"]
        self.assertEqual(resent, [])
        self.assertNotIn("single_exit_in_flight", names(result))
        self.assertNotIn("no_double_sell", names(result))


class StaleDataTests(HarnessCase):
    def test_halt_heartbeats_never_fire_price_exits_on_the_stale_pre_halt_print(self):
        result = replay("halt_stale", 3, "scalp")
        late = events(result, "late_print")
        self.assertEqual(len(late), 1)
        self.assertInvariantsHold(result)
        self.assertGreater(result.invariant_passes["no_stale_price_exit"], 0)

    def test_late_delivered_print_below_the_stop_does_not_drive_a_stop(self):
        """Wave 8 defect 2: the late print (stamped 14:53:10Z, received 15:10:00Z, below the stop) built a "new"
        completed 1m bar; the bar path routed a stop_loss on it. The bar is now consumed without a price exit."""
        result = replay("halt_stale", 3, "scalp")
        [late] = events(result, "late_print")
        price_exits = [item for event in events(result) if event["t"] >= late["t"]
                       for item in event.get("engine", []) if len(item) == 3 and item[1] in replay_soak.STOP_REASONS]
        self.assertEqual(price_exits, [])
        self.assertNotIn("no_stale_price_exit", names(result))
        [end] = events(result, "end")
        self.assertEqual([p[3] for p in end["summary"]["positions"]], ["session_flatten"])

    def test_zero_dte_flatten_fires_on_time_alone_while_prices_are_stale(self):
        for horizon in ("scalp", "intraday"):
            with self.subTest(horizon=horizon):
                result = replay("zero_dte_flatten", 3, horizon)
                self.assertInvariantsHold(result)
                [routed] = [e for e in events(result)
                            if any(item[1:] == ["zero_dte_flatten", "submitted"] for item in e.get("engine", []))][:1]
                at = datetime.fromisoformat(routed["t"])
                last_print = datetime.fromisoformat(routed["last"][2])
                self.assertEqual(at.astimezone(replay_soak.ET).strftime("%H:%M"), "15:30")
                self.assertGreater((at - last_print).total_seconds(), replay_soak.FRESH_MS / 1000)
                self.assertNotIn("session_flatten", names(result))

    def test_delayed_and_stale_quotes_leave_the_0dte_exit_unresolved(self):
        result = replay("option_delayed_quotes", 4, "scalp")
        self.assertInvariantsHold(result)
        self.assertFalse(events(result, "option_fill"))
        [position] = {item[0] for item in engine_items(result) if item[1:] == ["zero_dte_flatten", "unresolved_exit"]}
        [end] = events(result, "end")
        self.assertEqual([row[1:] for row in end["summary"]["positions"] if row[0] == position],
                         [["unresolved_exit", 3, "zero_dte_flatten", None]])
        scenario = build_scenario("option_delayed_quotes", 4, "AAPL", "scalp")
        delayed_below_stop = [q for q in scenario.quotes if q.bid < 1.3 and not q.is_live(q.received_at)]
        stale_above_target = [q for q in scenario.quotes if q.bid > 3.2 and not q.is_live(q.received_at)]
        self.assertTrue(delayed_below_stop and stale_above_target)
        self.assertGreater(result.invariant_passes["no_stale_price_exit"], 0)

    def test_option_stop_routes_on_a_live_quote(self):
        result = replay("option_delayed_quotes", 3, "scalp")
        self.assertInvariantsHold(result)
        [fill] = [e for e in result.events if e["event"] == "option_fill"]
        self.assertEqual(fill["reason"], "stop_loss")


class SpreadAndScaleOutTests(HarnessCase):
    def test_wide_spread_burst_keeps_level1_and_invariants(self):
        result = replay("wide_spread", 3, "scalp")
        self.assertInvariantsHold(result)
        [quotes] = events(result, "level1_quotes")
        self.assertGreater(quotes["widest_spread_pct"], 0.02)
        self.assertEqual({"bid", "ask", "bid_size", "ask_size", "quote_time_ms", "recv_ts_ms"} - set(quotes["widest"]),
                         set())

    def test_volatile_day_scales_out_with_exact_quantities(self):
        for horizon in ("scalp", "intraday"):
            with self.subTest(horizon=horizon):
                result = replay("volatile_scale_out", 3, horizon)
                self.assertInvariantsHold(result)
                self.assertGreaterEqual(result.stats["scale_outs"], 1)
                partial = [item for item in engine_items(result) if item[1] == "partial"]
                self.assertTrue(partial)
                for name in ("position_reconciliation", "no_double_sell", "nonnegative_quantity"):
                    self.assertNotIn(name, names(result))


class RejectedExitTests(HarnessCase):
    def test_single_rejection_is_surfaced_and_retried(self):
        result = replay("exit_rejected", 4, "scalp")
        self.assertInvariantsHold(result)
        self.assertEqual(result.stats["rejections"], 1)
        items = engine_items(result)
        failed = next(i for i, item in enumerate(items) if item[1] == "failed")
        self.assertTrue(any(len(item) == 3 and item[2] == "submitted" and item[0] == items[failed][0]
                            for item in items[failed:]))
        self.assertEqual(result.stats["surfaced_errors"], 0)

    def test_persistent_rejection_is_surfaced_as_error_then_retried_never_dropped(self):
        for horizon in ("scalp", "intraday"):
            with self.subTest(horizon=horizon):
                result = replay("exit_rejected", 3, horizon)
                self.assertInvariantsHold(result)
                self.assertEqual(result.stats["rejections"], paper_automation.MAX_EXIT_ATTEMPTS)
                self.assertEqual(result.stats["surfaced_errors"], 1)
                errored = [e for e in events(result) for p in e.get("positions", []) if p[1] == "error"]
                retried = [e for e in events(result) for item in e.get("engine", []) if item[1] == "error_retry"]
                self.assertTrue(errored and retried)
                wait = datetime.fromisoformat(retried[0]["t"]) - datetime.fromisoformat(errored[0]["t"])
                self.assertLessEqual(wait, replay_soak.ERROR_RETRY + replay_soak.RETRY_GRACE)
                # The retried exit sold the position's whole quantity through the exit engine: nothing is left in
                # error and no strategy sell touched its shares.
                [end] = events(result, "end")
                self.assertNotIn("error", [p[1] for p in end["summary"]["positions"]])

    def test_error_position_shares_stay_with_the_exit_engine(self):
        """Wave 8 defect 3: a strategy SELL sold an error (manual action) position's shares outside the exit engine."""
        for horizon in ("scalp", "intraday"):
            with self.subTest(horizon=horizon):
                result = replay("exit_rejected", 3, horizon)
                self.assertFalse(names(result) & {"no_double_sell", "position_reconciliation"})


class EntryCutoffTests(HarnessCase):
    def test_no_entries_after_the_flatten_time(self):
        """Wave 8 defect 1: entries were claimed after 15:30 ET on a zero_dte profile (and after 15:55 ET otherwise)."""
        self.assertNotIn("no_entry_after_flatten", names(replay("zero_dte_flatten", 3, "scalp")))
        self.assertNotIn("no_entry_after_flatten", names(replay("halt_stale", 3, "scalp")))

    def test_refused_late_entries_are_visible_as_no_order_jobs(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=SCRATCH) as directory:
            db = Path(directory) / "cutoff.sqlite3"
            result = run_scenario("zero_dte_flatten", 3, symbol="AAPL", horizon="scalp", db_path=db)
            with closing(sqlite3.connect(db)) as connection:
                refused = connection.execute(
                    "SELECT candle, cutoff, reason FROM paper_automation_jobs WHERE status='no_order' AND reason LIKE "
                    "'No new entries from 15:25 ET%' ORDER BY candle").fetchall()
                late_buys = connection.execute(
                    "SELECT count(*) FROM paper_orders WHERE side='buy' AND submitted_at >= ?",
                    ("2026-12-15T20:25:00",)).fetchone()[0]
        self.assertInvariantsHold(result)
        self.assertTrue(refused)
        self.assertTrue(all(row[1] >= "2026-12-15T20:25:00" for row in refused))
        self.assertIn("flattens at 15:30 ET", refused[0][2])
        self.assertEqual(late_buys, 0)


class SwingTests(HarnessCase):
    def test_swing_start_is_refused_without_the_overnight_opt_in(self):
        with TemporaryDirectory(dir=SCRATCH) as directory:
            result = check_swing_admission(Path(directory) / "swing.sqlite3")
        self.assertTrue(result["refusal_mentions_flag"])
        self.assertTrue(result["accepted_run"])

    def test_swing_carries_overnight_and_a_day_two_gap_fills_at_the_open(self):
        result = replay("multi_day_swing", 4)
        self.assertInvariantsHold(result)
        self.assertIn("carry", result.exercised)
        self.assertEqual(result.stats["gap_stops"], 1)
        [started] = events(result, "run_started")
        self.assertEqual((started["interval"], started["overnight"]), ("1d", True))

    def test_swing_carry_is_flattened_when_the_opt_in_is_removed(self):
        result = replay("multi_day_swing", 3)
        self.assertInvariantsHold(result)
        [restart] = events(result, "restart")
        self.assertEqual(restart["label"], "restart_without_overnight")
        self.assertTrue(restart["open"])
        self.assertIn(["session_flatten", "submitted"], [item[1:] for item in engine_items(result)])


class DeterminismTests(unittest.TestCase):
    def test_same_seed_gives_byte_identical_event_logs(self):
        first = replay("gap_down_stop", 3, "scalp")                 # includes two restarts and a gap stop
        second = run_scenario("gap_down_stop", 3, horizon="scalp")  # a fresh process-independent rerun
        self.assertEqual(first.event_bytes(), second.event_bytes())
        self.assertEqual(first.digest(), second.digest())
        self.assertNotEqual(first.digest(), replay("gap_up", 3, "scalp").digest())
        self.assertNotEqual(first.event_bytes(), replay("gap_down_stop", 3, "intraday").event_bytes())


# --- planted violations: every check bites ---------------------------------------------------------------------

class PlantedViolationTests(unittest.TestCase):
    """Each test patches one production behaviour into a violation and asserts the harness reports it."""

    def test_double_sell_is_detected(self):
        real = paper_automation.submit_order

        def twice(connection, book, symbol, action, request_id, quantity, cursor, **kwargs):
            order = real(connection, book, symbol, action, request_id, quantity, cursor, **kwargs)
            if action == "sell" and str(request_id).startswith("exit-"):
                real(connection, book, symbol, action, request_id + "-dup", quantity, cursor, **kwargs)
            return order

        with patch.object(paper_automation, "submit_order", twice):
            result = morning("normal_trend", 3)
        self.assertTrue({"no_double_sell", "single_exit_in_flight"} <= names(result))

    def test_stop_loosening_is_detected(self):
        real = exits.apply_actions

        def loosen(profile, state, bar, actions):
            new = real(profile, state, bar, actions)
            return replace(new, stop=round(new.stop - 0.05, 10))

        with patch.object(exits, "apply_actions", loosen):
            result = morning("normal_trend", 3)
        self.assertIn("stop_ratchets_only", names(result))

    def test_price_exit_on_stale_data_is_detected(self):
        real = paper_automation._evaluate_profile

        def stale_stop(db_path, row, now):
            decision, *rest = real(db_path, row, now)
            with paper_automation._reader(db_path) as reader:
                trade = paper_automation._last_trade(reader, row["code"])
            if decision is None and trade and now.timestamp() * 1000 - trade["source_time_ms"] > 120_000:
                decision = paper_automation.risk_rules.ExitDecision("exit", "stop_loss", None, rest[0], None)
            return (decision, *rest)

        with patch.object(paper_automation, "_evaluate_profile", stale_stop):
            result = run_scenario("zero_dte_flatten", 3, horizon="scalp")     # holds through quiet midday
        self.assertIn("no_stale_price_exit", names(result))

    def test_missing_session_flatten_is_detected(self):
        # A wide-stop, no-target profile holds its first entry all day, so only the session flatten closes it.
        hold = replace(build_scenario("normal_trend", 3, "AAPL", "scalp"), profile_changes=(
            ("stop_atr", 8.0), ("target_atr", None), ("max_hold_bars", None), ("breakeven_after_r", None)))
        control = run_replay(hold)
        self.assertNotIn("session_flatten", names(control))
        self.assertIn(["session_flatten", "submitted"], [item[1:] for item in engine_items(control)])
        with patch.object(paper_automation, "_session_flatten_time", lambda moment: None):
            result = run_replay(hold)
        self.assertIn("session_flatten", names(result))

    def test_fill_at_the_stop_instead_of_the_market_is_detected(self):
        real = paper._fill

        def favourable(connection, account, order, observation, price):
            if order["side"] == "sell":
                price = price + Decimal("1.25")
            return real(connection, account, order, observation, price)

        with patch.object(paper, "_fill", favourable):
            result = morning("gap_down_stop", 3)
        self.assertTrue({"fill_at_next_print", "gap_stop_at_open"} <= names(result))

    def test_cash_leak_is_detected(self):
        real = paper.trade_balances

        def leak(account, side, quantity, price, *, close=False):
            balances = real(account, side, quantity, price, close=close)
            balances["cash"] = str(Decimal(balances["cash"]) - Decimal("0.01"))
            return balances

        with patch.object(paper, "trade_balances", leak):
            result = morning("normal_trend", 3)
        self.assertIn("cash_conservation", names(result))

    def test_network_call_in_the_hot_path_is_detected(self):
        real = paper_automation.monitor_exits

        def chatty(db_path, **kwargs):
            try:
                option_chain.quotes(db_path, ["AAPL261215C00250000"])
            except AssertionError:
                pass                                   # the engine swallows it; the harness still records it
            return real(db_path, **kwargs)

        with patch.object(paper_automation, "monitor_exits", chatty):
            result = morning("normal_trend", 3)
        self.assertIn("no_hot_path_io", names(result))

    def test_silently_dropped_exit_is_detected(self):
        def drop(connection, position_id, attempts, reason):
            connection.execute("UPDATE automation_positions SET status='closed', exit_order=NULL WHERE id=?",
                               (position_id,))

        with patch.object(paper_automation, "_exit_failed", drop):
            result = morning("exit_rejected", 4)
        self.assertTrue({"exit_failure_handled", "position_reconciliation"} <= names(result))

    def test_ignored_stop_is_detected(self):
        real = paper_automation._route_exit

        def ignore(db_path, row, decision, *args, **kwargs):
            return None if decision.reason == "stop_loss" else real(db_path, row, decision, *args, **kwargs)

        with patch.object(paper_automation, "_route_exit", ignore):
            result = morning("gap_down_stop", 3)
        self.assertIn("stop_enforced", names(result))

    def test_restart_that_loses_a_pending_exit_is_detected(self):
        real = paper_automation.stop_previous_runs

        def lossy(db_path):
            real(db_path)
            with closing(sqlite3.connect(db_path)) as connection, connection:
                connection.execute("UPDATE automation_positions SET status='open', exit_order=NULL "
                                   "WHERE status='exiting'")

        with patch.object(paper_automation, "stop_previous_runs", lossy):
            result = morning("gap_down_stop", 3)
        self.assertIn("restart_preserves", names(result))

    def test_overnight_carry_without_the_opt_in_is_detected(self):
        with patch.object(paper_automation, "overnight_allowed", lambda: True):
            result = run_scenario("multi_day_swing", 3)
        self.assertIn("session_flatten", names(result))

    def test_engine_error_events_are_detected(self):
        def boom(db_path, row, now):
            raise RuntimeError("planted")

        with patch.object(paper_automation, "_evaluate_profile", boom):
            result = morning("normal_trend", 3)
        self.assertIn("engine_no_errors", names(result))

    # Wave 8: each engine fix removed again is caught by its (now unallowed) invariant.
    def test_removed_entry_cutoff_is_detected(self):
        with patch.object(paper_automation, "_entry_time_refusal", lambda cfg, now: None):
            result = run_scenario("zero_dte_flatten", 3, horizon="scalp")
        self.assertIn("no_entry_after_flatten", names(result))

    def test_late_print_treated_as_on_time_is_detected(self):
        real = bar_reads.completed_bars

        def on_time(*args, **kwargs):
            return [(candle, False) for candle, _ in real(*args, **kwargs)]

        with patch.object(bar_reads, "completed_bars", on_time):
            result = run_scenario("halt_stale", 3, horizon="scalp")
        self.assertIn("no_stale_price_exit", names(result))

    def test_abandoned_error_position_is_detected(self):
        real = paper_automation._sell_refusal

        def ignores_errors(connection, run_id, symbol):
            reason = real(connection, run_id, symbol)
            return None if reason and "failed" in reason else reason

        with patch.object(paper_automation, "_recover_error", lambda db_path, row, now: None):
            abandoned = run_scenario("exit_rejected", 3, horizon="intraday")
            with patch.object(paper_automation, "_sell_refusal", ignores_errors):
                sold = run_scenario("exit_rejected", 3, horizon="intraday")
        self.assertIn("exit_failure_handled", names(abandoned))
        self.assertFalse({"no_double_sell", "position_reconciliation"} & names(sold))


class CheckerUnitTests(unittest.TestCase):
    """The checker on hand-built ledgers (no engine), for the rules hardest to reach through a scenario."""

    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.directory = TemporaryDirectory(dir=SCRATCH)
        self.db = Path(self.directory.name) / "invariants.sqlite3"
        initialize_database(self.db)
        self.now = datetime(2026, 12, 15, 16, 0, tzinfo=UTC)

    def tearDown(self):
        self.directory.cleanup()

    def test_planted_pending_sell_without_a_buy_is_a_double_sell(self):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("INSERT INTO paper_orders (account_id,request_id,symbol,action,side,requested_quantity,"
                               "quantity,submitted_at,after_id,status,order_type) VALUES "
                               "('live','bad','AAPL','sell','sell','2',2,?,0,'pending','market')", (self.now.isoformat(),))
        checker = InvariantChecker(self.db, Decimal("1000"))
        checker.check(PassContext(self.now, "planted"))
        self.assertIn("no_double_sell", {failure.name for failure in checker.failures})

    def test_stop_moving_against_the_trade_is_flagged_once_open(self):
        profile = exits.default_profile("scalp")
        state = exits.open_state(profile, "long", 100, 2, 1).to_dict()
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("INSERT INTO paper_automation_runs (id,book,symbol,interval,strategy,short_window,"
                               "long_window,started_at,test_mode) VALUES ('r','live','AAPL','1m','s',2,3,?,0)",
                               (self.now.isoformat(),))
            connection.execute("INSERT INTO automation_positions (id,run,book,symbol,code,instrument,venue,quantity,"
                               "entry_price,exit_plan,high_water,sizing,gates,created_at,opened_at,status,exit_state) "
                               "VALUES ('p','r','live','AAPL','AAPL','stock','local',0,'100','{}',100,'{}','{}',?,?,"
                               "'open',?)", (self.now.isoformat(), self.now.isoformat(),
                                             json.dumps({"profile": profile.to_dict(), "state": state})))
        checker = InvariantChecker(self.db, Decimal("1000"))
        checker.check(PassContext(self.now, "before"))
        state["stop"] -= 1
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE automation_positions SET exit_state=? WHERE id='p'",
                               (json.dumps({"profile": profile.to_dict(), "state": state}),))
        checker.check(PassContext(self.now, "after"))
        self.assertEqual([f.name for f in checker.failures], ["stop_ratchets_only"])


# --- soak and CLI ----------------------------------------------------------------------------------------------

class SoakTests(unittest.TestCase):
    def test_soak_plan_is_deterministic_and_respects_horizons(self):
        plan = soak_plan(seeds=3, days=2, horizons=("scalp", "swing"), symbols=("SPY", "NVDA"))
        self.assertEqual(plan, soak_plan(seeds=3, days=2, horizons=("scalp", "swing"), symbols=("SPY", "NVDA")))
        self.assertEqual(len(plan), 3 * 2 * 2 * 2)
        for _, _, _, horizon, name, _ in plan:
            self.assertIn(horizon, replay_soak.SCENARIO_HORIZONS[name])
        self.assertEqual({p[4] for p in plan if p[3] == "swing"}, {"multi_day_swing"})

    def test_small_soak_counts_invariants_and_reports_only_known_defects(self):
        report = run_soak(seeds=1, days=1, horizons=("intraday",), symbols=("SPY", "NVDA"),
                          scenarios=("chop", "volatile_scale_out", "gap_up"))
        self.assertEqual(report.runs, 2)
        self.assertLess(report.seconds, 30)
        self.assertGreater(report.invariant_passes["cash_conservation"], 0)
        self.assertEqual(set(report.invariant_passes), set(INVARIANTS))
        self.assertEqual(report.failures, [])
        json.dumps(report.to_dict())
        self.assertEqual(len(report.digests), 2)

    def test_failing_soak_names_the_first_seed_and_a_replay_command(self):
        real = paper.trade_balances

        def leak(account, side, quantity, price, *, close=False):      # planted: a sell loses one cent
            balances = real(account, side, quantity, price, close=close)
            if side == "sell":
                balances["cash"] = str(Decimal(balances["cash"]) - Decimal("0.01"))
            return balances

        with patch.object(paper, "trade_balances", leak):
            report = run_soak(seeds=2, days=1, horizons=("scalp",), symbols=("AAPL",), scenarios=("gap_down_stop",))
        self.assertFalse(report.passed)
        self.assertEqual(report.first_failing_seed, 0)
        self.assertEqual(report.reproduction,
                         "python -m scripts.run_replay_soak --replay gap_down_stop --seed 0 --symbols AAPL "
                         "--horizons scalp")
        self.assertGreater(report.invariant_failures["cash_conservation"], 0)
        self.assertEqual([item["scenario_seed"] for item in report.failures], [0, 1000])
        self.assertTrue(report.failures[0]["event_excerpt"])
        self.assertIn("reproduce: python -m scripts.run_replay_soak", replay_soak.format_summary(report))


class CliTests(unittest.TestCase):
    def test_cli_writes_report_prints_table_and_exit_code_follows_the_result(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=SCRATCH) as directory:
            out = Path(directory) / "soak" / "report.json"
            stdout = io.StringIO()
            with patch("sys.stdout", stdout):
                code = run_replay_soak.main(["--seeds", "1", "--days", "1", "--horizons", "intraday", "--symbols",
                                             "SPY", "--scenarios", "volatile_scale_out", "--out", str(out), "--quiet"])
            report = json.loads(out.read_text())
            self.assertEqual(code, 0 if report["passed"] else 1)
            self.assertEqual(report["runs"], 1)
            self.assertIn("cash_conservation", stdout.getvalue())
            events_path = Path(directory) / "events.json"
            with patch("sys.stdout", io.StringIO()):
                code = run_replay_soak.main(["--replay", "gap_down_stop", "--seed", "3", "--symbols", "AAPL",
                                             "--horizons", "scalp", "--events", str(events_path)])
            replayed = json.loads(events_path.read_text())
            self.assertEqual(code, 0 if replayed["passed"] else 1)
            self.assertEqual(replayed["digest"], replay("gap_down_stop", 3, "scalp").digest())
            self.assertTrue(replayed["events"])

    def test_cli_rejects_unknown_names(self):
        with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            run_replay_soak.main(["--horizons", "weekly"])


if __name__ == "__main__":
    unittest.main()
