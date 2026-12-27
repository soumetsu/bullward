"""Wave 8 live paper engine defects found by the replay/soak harness (fix-engine-defects).

1. No new entry once the run profile's flatten time is near or past (ENTRY_CUTOFF_LEAD before 15:55 ET for
   session_close, before 15:30 ET for zero_dte), on every live entry path, with a visible no_order reason.
2. A late-delivered (stale) print never drives a price exit, neither through the tick path nor through the
   completed-bar path; bars that closed while the engine was down are still caught up.
3. Error positions stay owned by the exit engine: strategy and reviewed SELLs refuse, no new entry opens on the
   symbol, and the exit engine retries them (ERROR_RETRY_SECONDS) or closes them when their shares are gone.
4. Bounded per-pass reads: the exit engine and paper.process_live_account read only the minutes after their last
   processed bar / P&L event through the observations(ticker, source_time_ms, id) index, with results identical
   to the full-history scan.

Fake clocks, recorded trades only, no network and no model calls.
"""
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import os
import shutil
import sqlite3
from unittest.mock import patch
from uuid import uuid4

from backend import bar_reads, decisions, exits, paper, paper_automation as pa, risk
from backend.observations import record_observation
from backend.paper import process_live_account, stamp, transaction
from backend.tests.test_exit_engine import ProfileCase, custom
from backend.tests.test_review_fixes_w7_live import LiveCase
from backend.tests.test_wave2_automation import CLOCK, trade

DAY = datetime(2026, 12, 15, tzinfo=UTC)                 # regular Tuesday session, 14:30Z to 21:00Z


class At(datetime):
    """A settable clock for the modules that read datetime.now (the test cases pin it to CLOCK otherwise)."""
    current = CLOCK

    @classmethod
    def now(cls, tz=None):
        return cls.current if tz is None or tz is UTC else cls.current.astimezone(tz)


@contextmanager
def clock(moment):
    At.current = moment
    with patch.object(pa, "datetime", At), patch.object(paper, "datetime", At), \
            patch.object(decisions, "datetime", At):
        yield


def late_trade(db, price, market_at, received_at, symbol="AAPL"):
    """A print stamped ``market_at`` that reached the feed only at ``received_at``."""
    return record_observation(db, {"id": symbol, "price": price, "time": int(market_at.timestamp() * 1000),
                                   "kind": "stock_snapshot"}, received_at)


def cfg(profile):
    return {"exit_profile": None if profile is None else profile.to_dict(), "risk_overrides": {}}


def entry_snapshot(signal="up", close=100.0, candle="2026-12-15T20:30:00Z", interval="15m"):
    end = datetime.fromisoformat(candle.replace("Z", "+00:00"))
    candles = [{"timestamp": (end - timedelta(minutes=19 - i)).strftime("%Y-%m-%dT%H:%M:%SZ"), "open": close,
                "high": close + 0.5, "low": close - 0.5, "close": close} for i in range(20)]
    return {"missing": [], "candles": candles, "facts": {
        "signal": {"crossover": signal}, "sma": {"crossover": signal}, "market_data": "observed",
        "account": {"shares": 0, "cash": "100000", "value": "100000"}, "order_size": 1, "sell_size": 0,
        "close": close, "candle_timestamp": candle, "symbol": "AAPL", "interval": interval}}


class EntryCutoffCase(LiveCase):
    def job_at(self, run_id, now, *, status="awaiting_capture", snapshot_id=None, candle=None):
        job_id = uuid4().hex
        with transaction(self.db) as c:
            run = pa._run(c, run_id)
            c.execute("""INSERT INTO paper_automation_jobs (id, run_id, book, symbol, interval, strategy, candle,
                         cutoff, cursor, snapshot_id, status) VALUES (?, ?, ?, 'AAPL', ?, ?, ?, ?, NULL, ?, ?)""",
                      (job_id, run_id, run["book"], run["interval"], run["strategy"],
                       candle or (now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:00Z"),
                       stamp(now - timedelta(seconds=30)), snapshot_id, status))
        return job_id

    def indicator_buy(self, run_id, now):
        job_id = self.job_at(run_id, now)
        trade(self.db, "AAPL", 100.0, now - timedelta(seconds=1))      # fresh Level 1 quote for the entry gate
        with clock(now), transaction(self.db) as c:
            return pa._apply_indicator(c, run_id, job_id, entry_snapshot(), "SMA", cfg=pa._settings(c, run_id),
                                       level="balanced")

    def saved_buy_at(self, run_id, now, facts_extra):
        candle = (now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:00Z")
        job_id = self.job_at(run_id, now, status="analyzing", snapshot_id="snap-w8", candle=candle)
        interval = self.rows("SELECT interval FROM paper_automation_runs WHERE id=?", run_id)[0]["interval"]
        decision = {"snapshot_id": "snap-w8", "status": "valid", "reviewer": {"answers": {"verdict": "accept"}},
                    "explanation": "ok", "capture": None, "visual_comparison": None, "proposal": "buy",
                    "eligible_for_paper_order": True, "quantity": 1,
                    "facts": {"account": {"book": "live"}, "symbol": "AAPL", "interval": interval,
                              "candle_timestamp": candle, "market_data": "observed", **facts_extra}}
        with transaction(self.db) as c:
            c.execute("INSERT INTO decisions VALUES (?, ?)", ("dec-w8", json.dumps(decision)))
        return job_id

    def job_row(self, job_id):
        return self.rows("SELECT status, reason, order_id FROM paper_automation_jobs WHERE id=?", job_id)[0]

    def orders(self):
        return self.rows("SELECT side, quantity, status FROM paper_orders ORDER BY id")


class EntryDeadlineTests(EntryCutoffCase):
    def test_deadline_per_profile_and_calendar(self):
        noon = DAY.replace(hour=16)
        intraday, zero = exits.default_profile("intraday"), custom(horizon="scalp", flatten="zero_dte")
        self.assertEqual(pa.ENTRY_CUTOFF_LEAD, timedelta(minutes=5))
        self.assertEqual(pa.entry_deadline(cfg(intraday), noon),
                         (DAY.replace(hour=20, minute=50), DAY.replace(hour=20, minute=55)))     # 15:50 / 15:55 ET
        self.assertEqual(pa.entry_deadline(cfg(zero), noon),
                         (DAY.replace(hour=20, minute=25), DAY.replace(hour=20, minute=30)))     # 15:25 / 15:30 ET
        self.assertIsNone(pa.entry_deadline(cfg(None), noon))
        swing = exits.default_profile("swing")
        # Swing without the opt-in is flattened by the live engine, so entries stop like session_close ones ...
        self.assertEqual(pa.entry_deadline(cfg(swing), noon)[1], DAY.replace(hour=20, minute=55))
        with patch.dict(os.environ, {"INVEST_ALLOW_OVERNIGHT": "1"}):
            self.assertIsNone(pa.entry_deadline(cfg(swing), noon))                   # ... and may hold overnight
        half_day = datetime(2026, 11, 27, 16, 0, tzinfo=UTC)                         # 13:00 ET close
        self.assertEqual(pa.entry_deadline(cfg(zero), half_day),
                         (half_day.replace(hour=17, minute=50), half_day.replace(hour=17, minute=55)))
        saturday = datetime(2026, 12, 19, 16, 0, tzinfo=UTC)
        self.assertEqual(pa.entry_deadline(cfg(intraday), saturday), (saturday, saturday))
        self.assertIn("regular session is closed", pa._entry_time_refusal(cfg(intraday), saturday))

    def test_refusal_boundary(self):
        profile = cfg(exits.default_profile("intraday"))
        cutoff = DAY.replace(hour=20, minute=50)
        self.assertIsNone(pa._entry_time_refusal(profile, cutoff - timedelta(microseconds=1)))
        reason = pa._entry_time_refusal(profile, cutoff)
        self.assertIn("No new entries from 15:50 ET", reason)
        self.assertIn("flattens at 15:55 ET", reason)
        self.assertIsNotNone(pa._entry_time_refusal(profile, DAY.replace(hour=21, minute=0, second=30)))  # after close


class EntryCutoffPathTests(EntryCutoffCase):
    def intraday_run(self, **extra):
        return self.start(mode=extra.pop("mode", "sma"), horizon="intraday", interval="15m", **extra)["run"]["id"]

    def test_indicator_entry_refused_at_the_cutoff_with_a_visible_reason(self):
        run_id = self.intraday_run()
        job = self.indicator_buy(run_id, DAY.replace(hour=20, minute=50))
        self.assertEqual(job["status"], "no_order", job)
        self.assertIn("No new entries from 15:50 ET", job["reason"])
        self.assertEqual((self.orders(), self.rows("SELECT * FROM automation_positions")), ([], []))
        job = self.indicator_buy(run_id, DAY.replace(hour=20, minute=49, second=59))
        self.assertEqual(job["status"], "pending", job)
        self.assertEqual([o["side"] for o in self.orders()], ["buy"])

    def test_late_candle_after_the_close_is_refused(self):
        """The last 1m candle is claimed after 16:00 ET: it must not leave a pending buy across the close."""
        run_id = self.start(mode="sma", horizon="scalp", interval="1m")["run"]["id"]
        job = self.indicator_buy(run_id, DAY.replace(hour=21, minute=0, second=1))
        self.assertEqual(job["status"], "no_order", job)
        self.assertEqual(self.orders(), [])

    def test_zero_dte_profile_stops_entries_at_1525_et(self):
        zero = custom(horizon="scalp", flatten="zero_dte").to_dict()
        run_id = self.start(mode="sma", interval="1m", exit_profile=zero)["run"]["id"]
        job = self.indicator_buy(run_id, DAY.replace(hour=20, minute=25))
        self.assertEqual(job["status"], "no_order", job)
        self.assertIn("flattens at 15:30 ET", job["reason"])
        self.assertEqual(self.orders(), [])

    def test_run_without_a_profile_keeps_its_entries(self):
        run_id = self.start(mode="sma")["run"]["id"]
        self.assertEqual(self.indicator_buy(run_id, DAY.replace(hour=20, minute=56))["status"], "pending")

    def test_saved_local_stock_entry_refused(self):
        run_id = self.intraday_run(mode="openai")
        now = DAY.replace(hour=20, minute=52)
        job_id = self.saved_buy_at(run_id, now, {"close": 100.0})
        with clock(now):
            pa.apply_saved_decision(self.db, run_id, job_id, "dec-w8")
        job = self.job_row(job_id)
        self.assertEqual(job["status"], "no_order", job)
        self.assertIn("No new entries", job["reason"])
        self.assertEqual(self.orders(), [])

    def test_saved_routed_option_entry_refused_before_the_route(self):
        run_id = self.intraday_run(mode="openai", options=True)
        now = DAY.replace(hour=20, minute=51)
        job_id = self.saved_buy_at(run_id, now, {"option_plan": {"action": "buy", "code": "AAPL261218C00100000"}})
        with clock(now), patch.object(pa.option_strategy, "route") as route:
            pa.apply_saved_decision(self.db, run_id, job_id, "dec-w8")
        route.assert_not_called()
        job = self.job_row(job_id)
        self.assertEqual((job["status"], job["order_id"]), ("no_order", None))
        self.assertIn("No new entries", job["reason"])
        self.assertEqual(self.rows("SELECT count(*) AS n FROM automation_positions")[0]["n"], 0)

    def test_saved_routed_entry_before_the_cutoff_still_routes(self):
        run_id = self.intraday_run(mode="openai", options=True)
        now = DAY.replace(hour=20, minute=40)
        job_id = self.saved_buy_at(run_id, now, {"option_plan": {"action": "buy", "code": "AAPL261218C00100000"}})
        with clock(now), patch.object(pa.option_strategy, "route") as route, patch.object(pa, "_record_routed_entry"):
            pa.apply_saved_decision(self.db, run_id, job_id, "dec-w8")
        route.assert_called_once()

    def test_sells_are_not_blocked_by_the_entry_cutoff(self):
        run_id = self.start(mode="sma")["run"]["id"]                         # no profile: crossover sells
        self.hold_shares(6)
        with transaction(self.db) as c:
            run = pa._run(c, run_id)
            plan = risk.build_exit_plan(100.0, stop_distance=1.0)
            pa._insert_position(c, run, {"id": "entry-w8", "symbol": "AAPL"}, code="AAPL", instrument="stock",
                                venue="local", quantity=6, entry_price=100.0, plan=plan, sizing={}, gates={},
                                opened_at=DAY.replace(hour=15, minute=0).isoformat())
        job_id = self.job_at(run_id, DAY.replace(hour=20, minute=58))
        snapshot = entry_snapshot("down")
        snapshot["facts"]["account"]["shares"] = snapshot["facts"]["sell_size"] = 6
        with clock(DAY.replace(hour=20, minute=58)), transaction(self.db) as c:
            job = pa._apply_indicator(c, run_id, job_id, snapshot, "SMA", cfg=pa._settings(c, run_id),
                                      level="balanced")
        self.assertEqual(job["status"], "pending", job)
        self.assertEqual(self.orders(), [{"side": "sell", "quantity": 6, "status": "pending"}])


class StalePrintTests(ProfileCase):
    """Defect 2: a stale or late-delivered print never drives a price exit."""

    def test_late_print_in_a_new_bar_does_not_fire_the_stop(self):
        base = CLOCK.replace(second=0) - timedelta(minutes=20)
        _, row = self.managed(custom(), opened=base)                                       # stop 98
        trade(self.db, "AAPL", 100.5, base + timedelta(minutes=1, seconds=10))
        self.assertEqual(pa.monitor_exits(self.db, now=base + timedelta(minutes=2, seconds=1)), [])
        self.assertEqual(self.pos()["last_bar"], (base + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        # Halt: the next print is stamped 2m10s but delivered 15 minutes later, far below the stop.
        late_trade(self.db, 96.0, base + timedelta(minutes=2, seconds=10), base + timedelta(minutes=17))
        events = pa.monitor_exits(self.db, now=base + timedelta(minutes=17, seconds=1))
        self.assertEqual(events, [])
        self.assertEqual(self.sells(), [])
        pos = self.pos()
        self.assertEqual(pos["status"], "open")
        self.assertEqual(pos["last_bar"], (base + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertAlmostEqual(pos["exit_state"]["state"]["stop"], 98.0)            # no stop move from it either
        self.assertEqual(pos["exit_state"]["state"]["bars_held"], 2)                # it still counts as held
        # A fresh print through the stop still exits through the tick path.
        trade(self.db, "AAPL", 97.9, base + timedelta(minutes=17, seconds=5))
        events = pa.monitor_exits(self.db, now=base + timedelta(minutes=17, seconds=6))
        self.assertIn((row["id"], "stop_loss", "submitted"), events)

    def test_stale_last_print_never_triggers_a_tick_exit(self):
        base = CLOCK.replace(second=0) - timedelta(minutes=5)
        _, row = self.managed(custom(), opened=base)
        late_trade(self.db, 97.0, base + timedelta(seconds=30), base + timedelta(minutes=3))   # same minute as entry
        self.assertEqual(pa.monitor_exits(self.db, now=base + timedelta(minutes=3, seconds=1)), [])
        self.assertEqual(self.sells(), [])

    def test_catch_up_after_a_restart_still_fires_on_on_time_bars(self):
        """Bars that closed while the engine was down were delivered on time: they are evaluated on restart."""
        base = CLOCK.replace(second=0) - timedelta(minutes=20)
        _, row = self.managed(custom(), opened=base)
        trade(self.db, "AAPL", 100.5, base + timedelta(minutes=1, seconds=10))
        trade(self.db, "AAPL", 97.5, base + timedelta(minutes=2, seconds=20))              # through the 98 stop
        trade(self.db, "AAPL", 99.0, base + timedelta(minutes=2, seconds=50))
        trade(self.db, "AAPL", 99.2, base + timedelta(minutes=9, seconds=55))
        events = pa.monitor_exits(self.db, now=base + timedelta(minutes=10))              # first pass after restart
        self.assertIn((row["id"], "stop_loss", "submitted"), events)

    def test_fixed_plan_late_bar_and_stale_tick_do_not_exit(self):
        base = CLOCK.replace(second=0) - timedelta(minutes=20)
        self.hold_shares(5)
        _, row = self.position(opened=base)                                                # stop 98
        trade(self.db, "AAPL", 100.5, base + timedelta(minutes=1, seconds=10))
        self.assertEqual(pa.monitor_exits(self.db, now=base + timedelta(minutes=2, seconds=1)), [])
        late_trade(self.db, 96.0, base + timedelta(minutes=2, seconds=10), base + timedelta(minutes=17))
        self.assertEqual(pa.monitor_exits(self.db, now=base + timedelta(minutes=17, seconds=1)), [])
        self.assertEqual(self.sells(), [])
        trade(self.db, "AAPL", 97.9, base + timedelta(minutes=17, seconds=5))
        self.assertIn((row["id"], "stop_loss", "submitted"),
                      pa.monitor_exits(self.db, now=base + timedelta(minutes=17, seconds=6)))

    def test_fixed_plan_time_cutoff_still_fires_without_a_fresh_print(self):
        base = CLOCK.replace(second=0) - timedelta(minutes=20)
        self.hold_shares(5)
        plan = risk.build_exit_plan(100.0, stop_distance=2, time_cutoff=CLOCK - timedelta(minutes=1))
        _, row = self.position(opened=base, plan=plan)
        trade(self.db, "AAPL", 100.5, base + timedelta(seconds=30))                         # stale by CLOCK
        self.assertIn((row["id"], "time_cutoff", "submitted"), pa.monitor_exits(self.db, now=CLOCK))

    def test_webull_stock_price_exit_limit_needs_a_fresh_last_print(self):
        trade(self.db, "AAPL", 100.0, CLOCK - timedelta(seconds=90))
        row = {"instrument": "stock", "code": "AAPL"}
        self.assertIsNone(pa._exit_price(self.db, row, {}, "stop_loss", CLOCK))
        self.assertIsNone(pa._exit_price(self.db, row, {}, "take_profit", CLOCK))
        self.assertEqual(pa._exit_price(self.db, row, {}, "session_flatten", CLOCK), Decimal("99.50"))
        trade(self.db, "AAPL", 100.0, CLOCK - timedelta(seconds=10))
        self.assertEqual(pa._exit_price(self.db, row, {}, "stop_loss", CLOCK), Decimal("99.50"))


class ErrorPositionTests(LiveCase):
    """Defect 3: error positions are owned, retried or closed by the exit engine; strategy SELLs refuse."""

    def errored(self, *, profile=True, exit_at=None, qty=10):
        base = CLOCK.replace(second=0) - timedelta(minutes=4)
        if profile:
            run_id, row = self.managed(custom(), opened=base, qty=qty)
        else:
            self.hold_shares(qty)
            run_id, row = self.position(opened=base, quantity=qty)
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET status='error', exit_reason='stop_loss', exit_attempts=?, "
                      "exit_at=?, note='Exit failed; manual action required: venue down.' WHERE id=?",
                      (pa.MAX_EXIT_ATTEMPTS, stamp(exit_at or CLOCK - timedelta(seconds=30)), row["id"]))
        return run_id, row

    def assert_sell_refused(self, run_id):
        job = self.crossover(run_id, "down")
        self.assertEqual(job["status"], "no_order", job)
        self.assertIn("exit engine owns this position", job["reason"])
        self.assertEqual(self.sells(), [])
        self.assertEqual(self.shares(), 10)

    def test_strategy_sell_refuses_a_fixed_plan_error_position(self):
        self.assert_sell_refused(self.errored(profile=False)[0])

    def test_strategy_sell_refuses_a_profile_error_position(self):
        self.assert_sell_refused(self.errored(profile=True)[0])

    def test_no_new_entry_while_an_error_position_is_open(self):
        run_id, _ = self.errored()
        with transaction(self.db) as c:
            self.assertTrue(pa._managed(c, run_id, "AAPL"))

    def test_error_position_is_retried_after_the_retry_interval(self):
        _, row = self.errored(exit_at=CLOCK - timedelta(seconds=pa.ERROR_RETRY_SECONDS) + timedelta(seconds=1))
        trade(self.db, "AAPL", 97.0, CLOCK - timedelta(seconds=2))                       # still through the stop
        self.assertEqual(pa.monitor_exits(self.db, now=CLOCK), [])
        self.assertEqual(self.pos()["status"], "error")
        events = pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=1))
        self.assertEqual(events[:2], [(row["id"], "error_retry"), (row["id"], "stop_loss", "submitted")])
        pos = self.pos()
        self.assertEqual((pos["status"], pos["exit_attempts"]), ("exiting", pa.MAX_EXIT_ATTEMPTS + 1))
        self.assertEqual(self.sells(), [{"quantity": 10, "status": "pending"}])
        # One more rejection returns it to error at once (no new burst of retries), still noted for the owner.
        with transaction(self.db) as c:
            c.execute("UPDATE paper_orders SET status='rejected', reason='Venue closed.' WHERE side='sell'")
        self.assertIn((row["id"], "failed"), pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=3)))
        pos = self.pos()
        self.assertEqual(pos["status"], "error")
        self.assertIn("manual action required", pos["note"])

    def test_error_position_reopens_when_the_exit_is_no_longer_due(self):
        _, row = self.errored(exit_at=CLOCK - timedelta(minutes=6))
        trade(self.db, "AAPL", 100.5, CLOCK - timedelta(seconds=2))                      # recovered above the stop
        self.assertEqual(pa.monitor_exits(self.db, now=CLOCK), [(row["id"], "error_retry")])
        pos = self.pos()
        self.assertEqual(pos["status"], "open")
        self.assertIn("Retrying the failed exit (stop_loss)", pos["note"])

    def test_error_position_closed_when_its_shares_were_sold_outside(self):
        _, row = self.errored()
        self.set_shares(0)
        self.assertEqual(pa.monitor_exits(self.db, now=CLOCK), [(row["id"], "closed")])
        pos = self.pos()
        self.assertEqual((pos["status"], pos["exit_reason"]), ("closed", "position_closed"))

    def test_final_failure_note_names_the_retry(self):
        base = CLOCK.replace(second=0) - timedelta(minutes=4)
        _, row = self.managed(custom(), opened=base)
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET status='exiting', exit_attempts=? WHERE id=?",
                      (pa.MAX_EXIT_ATTEMPTS, row["id"]))
            pa._exit_failed(c, row["id"], pa.MAX_EXIT_ATTEMPTS, "Venue closed.")
        pos = self.pos()
        self.assertEqual(pos["status"], "error")
        self.assertIn("manual action required (the exit engine retries every 5 minutes): Venue closed.", pos["note"])


def _plan(connection, sql, params):
    return " | ".join(row[3] for row in connection.execute("EXPLAIN QUERY PLAN " + sql, params))


class BoundedScanTests(ProfileCase):
    """Defect 4: bounded reads with results identical to the full-history scan."""

    def prints(self, start, minutes, *, step=20, base=100.0):
        for i in range(minutes * 60 // step):
            at = start + timedelta(seconds=i * step + 1)
            trade(self.db, "AAPL", round(base + (i % 7) * 0.1 - (i % 5) * 0.07, 2), at)

    def test_completed_bars_equal_the_full_scan_and_honour_revisions(self):
        start = DAY.replace(hour=15)
        self.prints(start, 30)
        # A revision whose original is inside the window and whose own market time is outside it.
        message = {"id": "AAPL", "price": 120.0, "time": int((start + timedelta(minutes=20, seconds=5)).timestamp()
                                                              * 1000), "kind": "trade"}
        record_observation(self.db, message, start + timedelta(minutes=20, seconds=5), source_event_id="t-1")
        record_observation(self.db, dict(message, price=100.4, time=int((start + timedelta(minutes=5)).timestamp()
                                                                         * 1000)),
                           start + timedelta(minutes=21), source_event_id="t-1")
        now = start + timedelta(minutes=30, seconds=10)
        lower = start + timedelta(minutes=12)
        full = {c["candle"]["timestamp"]: c["candle"] for c in paper._live_candles(self.db, "AAPL", now)
                if c["ended"] and c["candle"]["timestamp"] >= lower.strftime("%Y-%m-%dT%H:%M:%SZ")}
        with pa._reader(self.db) as reader:
            bounded = bar_reads.completed_bars(reader, "AAPL", lower, now)
        keys = ("timestamp", "open", "high", "low", "close")
        self.assertEqual([{k: c[k] for k in keys} for c, _ in bounded], [{k: c[k] for k in keys} for c in full.values()])
        self.assertNotEqual(full[(start + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")]["high"], 120.0)
        self.assertEqual([late for _, late in bounded], [False] * len(bounded))
        # paper._live_candles(since=...) gives the same minutes as its own full scan (volume aside).
        since = paper._live_candles(self.db, "AAPL", now, since=lower)
        self.assertEqual([{k: c["candle"][k] for k in keys} | {"ended": c["ended"]} for c in since],
                         [{k: c["candle"][k] for k in keys} | {"ended": c["ended"]}
                          for c in paper._live_candles(self.db, "AAPL", now)
                          if c["candle"]["timestamp"] >= lower.strftime("%Y-%m-%dT%H:%M:%SZ")])

    def test_bounded_queries_use_the_source_time_index(self):
        captured = []
        real_connect = sqlite3.connect

        class Recording:
            def __init__(self, inner):
                self.inner = inner

            def execute(self, sql, params=()):
                captured.append((sql, params))
                return self.inner.execute(sql, params)

            def __getattr__(self, name):
                return getattr(self.inner, name)

        trade(self.db, "AAPL", 100.0, CLOCK - timedelta(minutes=3))
        with pa._reader(self.db) as reader:
            bar_reads.completed_bars(Recording(reader), "AAPL", CLOCK - timedelta(minutes=5), CLOCK)
        with patch.object(paper.sqlite3, "connect", lambda *a, **k: Recording(real_connect(*a, **k))):
            paper._live_candles(self.db, "AAPL", CLOCK, since=CLOCK - timedelta(minutes=5))
        bounded = [item for item in captured if "source_time_ms >= ?" in item[0]]
        self.assertEqual(len(bounded), 2)
        with closing(sqlite3.connect(self.db)) as connection:
            for sql, params in bounded:
                plan = _plan(connection, sql, params)
                self.assertIn("USING INDEX observations_source_order (ticker=? AND source_time_ms>? AND "
                              "source_time_ms<?)", plan)
                self.assertNotIn("SCAN o", plan)

    def run_sessions(self, db):
        """Two sessions of prints with process_live_account passes, a 20-minute restart gap in the middle of the
        first session and a fill in the second; the first pass has no paper_pnl event yet."""
        with transaction(db) as c:
            c.execute("UPDATE paper_accounts SET shares=10, cost_basis='1000' WHERE id='live'")
        for day, gap in ((DAY, True), (DAY + timedelta(days=1), False)):
            start = day.replace(hour=15)
            for minute in range(45):
                for second in (5, 25, 45):
                    at = start + timedelta(minutes=minute, seconds=second)
                    record_observation(db, {"id": "AAPL", "price": round(100 + (minute % 9) * 0.25 + second / 100, 2),
                                            "time": int(at.timestamp() * 1000), "kind": "trade"}, at)
                    if gap and 15 <= minute < 35:
                        continue                                    # backend down: no passes, prints still recorded
                    with clock(at + timedelta(seconds=2)):
                        if not gap and minute == 20 and second == 5:
                            with transaction(db) as c:
                                paper.submit_order(c, "live", "AAPL", "buy", "w8-fill", 3, None)
                        process_live_account(db)

    def test_process_live_account_bounded_equals_full_scan(self):
        self.start(mode="sma")                      # creates the live account
        full_db = self.db.with_name("full.sqlite3")
        shutil.copyfile(self.db, full_db)
        self.assertEqual(self.rows("SELECT count(*) AS n FROM paper_pnl")[0]["n"], 0)
        bounded_calls = []
        real = paper._live_candles

        def recorded(db_path, symbol, cutoff, at_id=None, since=None):
            bounded_calls.append(since)
            return real(db_path, symbol, cutoff, at_id, since)

        with patch.object(paper, "_live_candles", recorded):
            self.run_sessions(self.db)
        with patch.object(paper, "_live_candles", lambda db_path, symbol, cutoff, at_id=None, since=None:
                          real(db_path, symbol, cutoff, at_id)):
            self.run_sessions(full_db)
        # The passes before the first candle closes have no P&L event yet (full history); every later one is bounded.
        first = next(i for i, since in enumerate(bounded_calls) if since is not None)
        self.assertEqual(bounded_calls[:first], [None] * first)
        self.assertTrue(0 < first <= 4)                            # the three passes of minute one plus the mark
        self.assertTrue(all(since is not None for since in bounded_calls[first:]))

        def ledger(db_path):
            with closing(sqlite3.connect(db_path)) as c:
                return ([tuple(r) for r in c.execute("SELECT * FROM paper_pnl ORDER BY id")],
                        [tuple(r) for r in c.execute("SELECT * FROM paper_fills ORDER BY rowid")],
                        [tuple(r) for r in c.execute("SELECT * FROM paper_accounts ORDER BY id")])

        bounded, full = ledger(self.db), ledger(full_db)
        self.assertEqual(bounded, full)
        marks = [row for row in bounded[0] if row[3] == "Candle close"]
        self.assertGreater(len(marks), 80)                         # both sessions marked, gap minutes caught up
        self.assertEqual(len(bounded[1]), 1)
