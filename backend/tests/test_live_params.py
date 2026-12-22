"""Schema-v8 durable live params, restart use, Webull exit claim and declared-delay regressions."""

from contextlib import closing
from datetime import timedelta
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from pydantic import ValidationError

from backend import database, paper_automation as pa, risk, signal_params
from backend.database import migrate_database
from backend.decisions import SnapshotRequest
from backend.paper import stamp, transaction
from backend.tests.test_wave2_automation import CLOCK, Case, trade


class MigrationV8Tests:
    def test_v7_database_adds_nullable_params_json_idempotently(self):
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            path = Path(folder) / "v7.sqlite3"
            with patch.object(database, "SCHEMA_VERSION", 7):
                migrate_database(path)
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute(
                    """INSERT INTO paper_automation_runs
                       (id, book, symbol, interval, strategy, short_window, long_window, started_at, test_mode)
                       VALUES ('run-v7', 'live', 'AAPL', '1m', 'sma-crossover-v1', 2, 3, '2026-12-15', 0)"""
                )
                connection.execute("INSERT INTO automation_run_settings (run, strategy) VALUES ('run-v7', 'sma')")
                assert "params_json" not in {row[1] for row in connection.execute(
                    "PRAGMA table_info(automation_run_settings)")}
            migrate_database(path)
            migrate_database(path)
            with closing(sqlite3.connect(path)) as connection:
                columns = {row[1]: row[2] for row in connection.execute(
                    "PRAGMA table_info(automation_run_settings)")}
                assert connection.execute("PRAGMA user_version").fetchone()[0] == database.SCHEMA_VERSION
                assert columns["params_json"] == "TEXT"
                assert connection.execute(
                    "SELECT strategy, params_json FROM automation_run_settings WHERE run='run-v7'"
                ).fetchone() == ("sma", None)


class DurableParamTests(Case):
    def seed(self, prices, start):
        for minute, price in enumerate(prices):
            at = start + timedelta(minutes=minute, seconds=5)
            trade(self.db, "AAPL", price, at)
            trade(self.db, "AAPL", price + 0.04, at + timedelta(seconds=20))

    def test_all_families_normalize_nested_and_flat_params(self):
        assert signal_params.normalize("rsi", {"rsi": {"period": 7}}) == {
            "period": 7, "bullish": 55.0, "bearish": 45.0,
        }
        assert signal_params.normalize("macd", {"fast": 8, "slow": 21, "signal": 5}) == {
            "fast": 8, "slow": 21, "signal": 5,
        }
        for family, definition in signal_params.PARAM_FAMILIES.items():
            assert signal_params.normalize(family, {}) == {
                key: (int(default) if kind == "int" else float(default))
                for key, (kind, _low, _high, default) in definition["fields"].items()
            }
        for bad in (
            ("rsi", {"period": 1}),
            ("macd", {"fast": 30, "slow": 20}),
            ("orb", {"opening_bars": 2.5}),
            ("adx", {"window": 7}),
            ("rsi_reversion", {"oversold": 40, "overbought": 60.5, "period": 11}),
            ("RSI+EMA+VWAP", {"period": 7}),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                signal_params.normalize(*bad)

    def test_params_are_persisted_reported_and_used_after_restart(self):
        start = CLOCK.replace(second=0, microsecond=0) - timedelta(minutes=12)
        self.seed([100 + minute * 0.8 for minute in range(11)], start)
        state = self.start(strategy="rsi", params={"rsi": {"period": 7, "bullish": 60, "bearish": 40}})
        run_id = state["run"]["id"]
        expected = {"period": 7, "bullish": 60.0, "bearish": 40.0}
        assert state["run"]["params"] == expected
        assert state["params"] == expected
        stored = self.rows("SELECT params_json FROM automation_run_settings WHERE run=?", run_id)[0]
        assert json.loads(stored["params_json"]) == expected
        with transaction(self.db) as connection:
            connection.execute("UPDATE paper_automation_runs SET started_at=? WHERE id=?",
                               (start.isoformat(), run_id))

        # Startup recovery retains live runs. The next completed candle must use the stored RSI(7), not the
        # legacy RSI(14) path (which would still be warming up on this history).
        pa.stop_previous_runs(self.db)
        trade(self.db, "AAPL", 108.04, CLOCK - timedelta(seconds=1))       # fresh L1 quote for the entry gate
        result = pa.claim_candle(
            self.db, run_id, SnapshotRequest(symbol="AAPL", timestamp=start + timedelta(minutes=9)), "Webull"
        )
        assert result["status"] == "pending", result
        resumed = pa.automation_state(self.db, run_id)
        signal = resumed["symbols"][0]["signal"]
        assert signal["strategy"] == "rsi"
        assert signal["signal"] == 1
        assert "RSI(7)" in signal["votes"][0]["reason"]
        assert resumed["run"]["params"] == expected

    def test_invalid_params_surface_as_validation_errors(self):
        with self.assertRaises(ValidationError) as caught:
            pa.AutomationStart(strategy="rsi", params={"rsi": {"unknown": 1}})
        assert "Unknown params for rsi" in str(caught.exception)


class WebullFixedPlanClaimTests(Case):
    def job_and_decision(self, run_id, suffix):
        job_id = f"job-{suffix}-{uuid4().hex}"
        decision_id = f"decision-{suffix}-{uuid4().hex}"
        candle = "2026-12-15T15:58:00Z" if suffix == "failed" else "2026-12-15T15:59:00Z"
        with transaction(self.db) as connection:
            run = pa._run(connection, run_id)
            connection.execute(
                """INSERT INTO paper_automation_jobs
                   (id, run_id, book, symbol, interval, strategy, candle, cutoff, snapshot_id, status)
                   VALUES (?, ?, ?, 'AAPL', '1m', ?, ?, ?, 'snapshot', 'analyzing')""",
                (job_id, run_id, run["book"], run["strategy"], candle,
                 stamp(CLOCK - timedelta(seconds=30))),
            )
            decision = {
                "snapshot_id": "snapshot", "status": "valid", "reviewer": {"answers": {"verdict": "accept"}},
                "explanation": "sell", "capture": None, "visual_comparison": None, "proposal": "sell",
                "eligible_for_paper_order": True, "quantity": 5,
                "facts": {"account": {"book": run["book"]}, "symbol": "AAPL", "interval": "1m",
                          "candle_timestamp": candle, "market_data": "observed", "close": 100.0},
            }
            connection.execute("INSERT INTO decisions VALUES (?, ?)", (decision_id, json.dumps(decision)))
        return job_id, decision_id

    def test_webull_sell_claim_prevents_stop_double_sell_and_releases_failed_attempt(self):
        run_id, row = self.position(venue="webull", opened=CLOCK - timedelta(minutes=4), quantity=5)
        with transaction(self.db) as connection:
            connection.execute("INSERT INTO sandbox_book VALUES ('live', 'paper-fingerprint', '{}')")

        failed_job, failed_decision = self.job_and_decision(run_id, "failed")

        def fail_before_ticket(db_path, job_id, *_args):
            assert self.rows("SELECT status FROM automation_positions WHERE id=?", row["id"])[0]["status"] == "exiting"
            with transaction(db_path) as connection:
                connection.execute("UPDATE paper_automation_jobs SET status='skipped', reason='preview failed' WHERE id=?",
                                   (job_id,))

        with patch.object(pa.option_strategy, "route", fail_before_ticket):
            pa.apply_saved_decision(self.db, run_id, failed_job, failed_decision)
        assert self.rows("SELECT status, exit_ref FROM automation_positions WHERE id=?", row["id"])[0] == {
            "status": "open", "exit_ref": None,
        }

        retry_job, retry_decision = self.job_and_decision(run_id, "retry")

        def submit_once(db_path, job_id, facts, action, qty):
            current = self.rows("SELECT status FROM automation_positions WHERE id=?", row["id"])[0]
            assert current["status"] == "exiting"                  # claim exists before submission
            with transaction(db_path) as connection:
                connection.execute("INSERT INTO tickets VALUES (?, 'live', 'AAPL', 'SELL', ?, '99.50', "
                                   "'submitted', ?, ?)", ("webull-sell", qty, stamp(CLOCK), job_id))
                connection.execute("UPDATE paper_automation_jobs SET status='submitted' WHERE id=?", (job_id,))

        with patch.object(pa.option_strategy, "route", submit_once):
            pa.apply_saved_decision(self.db, run_id, retry_job, retry_decision)
        claimed = self.rows("SELECT status, exit_ref FROM automation_positions WHERE id=?", row["id"])[0]
        assert claimed == {"status": "exiting", "exit_ref": "webull-sell"}

        trade(self.db, "AAPL", 97.5, CLOCK - timedelta(seconds=5))   # simultaneous stop would also want to SELL

        def duplicate(*_args):
            raise AssertionError("stop routed a second SELL")

        assert pa.monitor_exits(self.db, now=CLOCK, submit=duplicate) == []
        tickets = self.rows("SELECT side, qty, status FROM tickets WHERE code='AAPL'")
        assert tickets == [{"side": "SELL", "qty": 5, "status": "submitted"}]


    def test_routing_exception_releases_the_claim_so_a_later_stop_can_exit(self):
        run_id, row = self.position(venue="webull", opened=CLOCK - timedelta(minutes=4), quantity=5)
        with transaction(self.db) as connection:
            connection.execute("INSERT INTO sandbox_book VALUES ('live', 'paper-fingerprint', '{}')")
        job_id, decision_id = self.job_and_decision(run_id, "crash")
        with patch.object(pa.option_strategy, "route", side_effect=RuntimeError("crashed before any ticket")), \
                self.assertRaises(RuntimeError):
            pa.apply_saved_decision(self.db, run_id, job_id, decision_id)
        released = self.rows("SELECT status, exit_ref, exit_reason FROM automation_positions WHERE id=?", row["id"])[0]
        assert released == {"status": "open", "exit_ref": None, "exit_reason": None}

        trade(self.db, "AAPL", 97.5, CLOCK - timedelta(seconds=5))   # stop breached: exactly one SELL routes
        sells = []

        def submit(db_path, book, code, option, side, qty, limit, ref):
            sells.append((side, qty))
            with transaction(db_path) as connection:
                connection.execute("INSERT INTO tickets VALUES (?, ?, ?, ?, ?, ?, 'submitted', ?, NULL)",
                                   (ref, book, code, side, qty, str(limit), stamp(CLOCK)))
            return "submitted", "ok"

        pa.monitor_exits(self.db, now=CLOCK, submit=submit)
        pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=30), submit=submit)
        assert sells == [("SELL", 5)]

def test_declared_delay_is_not_hidden_by_zero_normalized_delay_minutes():
    quote = {
        "quote_time_ms": int(CLOCK.timestamp() * 1000),
        "recv_ts_ms": int(CLOCK.timestamp() * 1000),
        "delay_minutes": 0,
        "delay": 15,
    }
    reasons, metrics = risk.check_quote_age(quote, CLOCK)
    assert "delayed_quote" in {reason.code for reason in reasons}
    assert metrics["delay_minutes"] == 15


# --- Stock entry Level 1 gate (risk.STOCK_LIMITS) -------------------------------------------------------------

from backend.tests.test_engine_defects_w8 import DAY, EntryCutoffCase, clock, entry_snapshot   # noqa: E402

GATE_NOW = DAY.replace(hour=17)          # 12:00 ET, inside every entry window


class WebullStrategySelectionTests(EntryCutoffCase):
    def link_webull(self, positions=None):
        from datetime import UTC, datetime
        snapshot = {
            "cash": "100000", "buying_power": "100000", "option_power": "100000", "value": "100000",
            "day_change": "0", "gain_loss": "0", "position_details": positions or [], "broker_orders": [],
            "open_orders": 0, "open_order_keys": [], "synced": stamp(datetime.now(UTC)),
        }
        with transaction(self.db) as connection:
            connection.execute("INSERT OR REPLACE INTO sandbox_book VALUES ('live', 'paper-fingerprint', ?)",
                               (json.dumps(snapshot),))

    def test_webull_accepts_deterministic_and_combined_stock_strategies_but_not_deterministic_options(self):
        self.link_webull()
        options = {item["name"]: item for item in pa.strategy_options()["strategies"]}
        assert {"rsi_reversion", "adx", "orb", "vwap", "EMA+MACD+ADX"} <= set(options)
        assert options["rsi_reversion"]["kind"] == "signal"
        assert options["EMA+MACD+ADX"]["kind"] == "combined"
        for chosen in ("ema", "rsi_reversion", "EMA+MACD+ADX"):
            state = self.start(strategy=chosen, webull_paper=True)
            assert state["run"]["strategy_name"] == chosen
            pa.stop_automation(self.db, state["run"]["id"])
        with self.assertRaises(ValueError, msg="Options keep the reviewed contract-selection path"):
            self.start(mode="rsi", webull_paper=True, options=True)

    def test_deterministic_webull_signal_hands_off_after_the_database_transaction_and_records_gates(self):
        self.link_webull()
        start = GATE_NOW - timedelta(minutes=6)
        for minute, price in enumerate((105.0, 103.0, 101.0, 100.0, 104.0, 108.0)):
            at = start + timedelta(minutes=minute, seconds=5)
            trade(self.db, "AAPL", price, at)
            trade(self.db, "AAPL", price + 0.02, at + timedelta(seconds=20))
        trade(self.db, "AAPL", 108.02, GATE_NOW - timedelta(seconds=1))
        run_id = self.start(mode="sma", webull_paper=True)["run"]["id"]
        with transaction(self.db) as connection:
            connection.execute("UPDATE paper_automation_runs SET started_at=? WHERE id=?",
                               (start.isoformat(), run_id))

        def submit_ticket(db_path, job_id, facts, action, qty):
            current = self.rows("SELECT status FROM paper_automation_jobs WHERE id=?", job_id)[0]
            assert current["status"] == "routing"
            assert self.orders() == []
            with transaction(db_path) as connection:
                connection.execute("INSERT INTO tickets VALUES (?, 'live', ?, 'BUY', ?, '108.02', "
                                   "'submitted', ?, ?)", ("webull-buy-1", facts["symbol"], qty, stamp(GATE_NOW), job_id))
                connection.execute("UPDATE paper_automation_jobs SET status='submitted' WHERE id=?", (job_id,))

        with clock(GATE_NOW), patch.object(pa.option_strategy, "route", submit_ticket):
            claimed = pa.claim_candle(self.db, run_id,
                                      SnapshotRequest(symbol="AAPL", timestamp=start + timedelta(minutes=4)), "Webull")
        assert claimed["status"] == "submitted", claimed
        pos = self.rows("SELECT venue, status, entry_ref, gates FROM automation_positions WHERE run=?", run_id)[0]
        assert (pos["venue"], pos["status"], pos["entry_ref"]) == ("webull", "pending", "webull-buy-1")
        gates = json.loads(pos["gates"])
        assert gates["ok"] is True and gates["evaluated"] is True and gates["limits"] == "stock"

    def test_deterministic_webull_sell_claims_and_releases_or_attaches_exit_ticket(self):
        self.link_webull(positions=[{
            "symbol": "AAPL", "shares": 5, "basis": "500", "gain": "0",
            "price": "100", "value": "500", "instrument": "EQUITY", "source": "Webull paper",
        }])
        start = GATE_NOW - timedelta(minutes=12)
        for minute, price in enumerate((98.0, 101.0, 105.0, 108.0, 102.0, 96.0, 94.0)):
            at = start + timedelta(minutes=minute, seconds=5)
            trade(self.db, "AAPL", price, at)
            trade(self.db, "AAPL", price - 0.02, at + timedelta(seconds=20))
        run_id = self.start(mode="sma", webull_paper=True)["run"]["id"]
        pos_id = uuid4().hex
        plan = json.dumps({"side": "long", "entry_price": 105.0, "stop_loss": 97.0, "take_profit": 120.0})
        with transaction(self.db) as connection:
            connection.execute("UPDATE paper_automation_runs SET started_at=? WHERE id=?",
                               (start.isoformat(), run_id))
            # Fixed-plan Webull stock position (exit_state IS NULL) uses the protective exit claim.
            connection.execute("UPDATE automation_run_settings SET horizon=NULL, exit_profile=NULL WHERE run=?",
                               (run_id,))
            connection.execute(
                """INSERT INTO automation_positions
                   (id, run, book, symbol, code, instrument, venue, quantity, entry_price, exit_plan,
                    high_water, sizing, gates, entry_job, entry_ref, created_at, opened_at, status, exit_state)
                   VALUES (?, ?, 'live', 'AAPL', 'AAPL', 'stock', 'webull', 5, 105.0, ?, 108.0, '{}', '{}',
                           'buy-job', 'buy-ticket', ?, ?, 'open', NULL)""",
                (pos_id, run_id, plan, stamp(start), stamp(start)),
            )

        def fail_route(db_path, book, code, option, action, qty, limit, ref, **kwargs):
            assert self.rows("SELECT status FROM automation_positions WHERE id=?", pos_id)[0]["status"] == "exiting"
            assert (code, option, action, qty) == ("AAPL", False, "SELL", 5)
            raise ValueError("network fail")

        first_now = start + timedelta(minutes=6, seconds=30)
        with clock(first_now), patch.object(pa.venues, "submit", fail_route):
            failed = pa.claim_candle(self.db, run_id,
                                     SnapshotRequest(symbol="AAPL", timestamp=start + timedelta(minutes=5)), "Webull")
        assert failed["status"] == "skipped", failed
        assert self.rows("SELECT status, exit_ref, exit_reason FROM automation_positions WHERE id=?", pos_id)[0] == {
            "status": "open", "exit_ref": None, "exit_reason": "signal_reversal",
        }

        # Retry the original reversal without requiring a fresh signal or a review.
        second_now = first_now + timedelta(seconds=pa.EXIT_RETRY_SECONDS + 1)

        def succeed_route(db_path, book, code, option, action, qty, limit, ref, **kwargs):
            assert (book, code, option, action, qty) == ("live", "AAPL", False, "SELL", 5)
            assert self.rows("SELECT status FROM automation_positions WHERE id=?", pos_id)[0]["status"] == "exiting"
            with transaction(db_path) as connection:
                connection.execute("INSERT INTO tickets VALUES (?, 'live', 'AAPL', 'SELL', ?, '95.00', "
                                   "'submitted', ?, NULL)", (ref, qty, stamp(second_now)))
            return "submitted", "Fixture sell"

        with clock(second_now), patch.object(pa.venues, "submit", succeed_route):
            assert (pos_id, "signal_reversal", "submitted") in pa.monitor_exits(self.db, now=second_now)
        assert self.rows("SELECT status, exit_ref IS NOT NULL AS routed FROM automation_positions WHERE id=?",
                         pos_id)[0] == {"status": "exiting", "routed": 1}


class StockEntryGateTests(EntryCutoffCase):
    def buy_on_quote(self, *, age_s=1.0, **quote):
        run_id = self.start(mode="sma")["run"]["id"]
        job_id = self.job_at(run_id, GATE_NOW)
        if quote.pop("no_quote", False) is False:
            trade(self.db, "AAPL", 100.0, GATE_NOW - timedelta(seconds=age_s), **quote)
        with clock(GATE_NOW), transaction(self.db) as connection:
            job = pa._apply_indicator(connection, run_id, job_id, entry_snapshot(), "SMA",
                                      cfg=pa._settings(connection, run_id), level="balanced")
        return job

    def assert_blocked(self, job, text):
        assert job["status"] == "no_order", job
        assert "Level 1 quote gate" in job["reason"], job["reason"]
        assert text in job["reason"], job["reason"]
        assert self.orders() == []
        assert self.rows("SELECT * FROM automation_positions") == []

    def test_fresh_tight_quote_enters_and_records_the_evaluated_gate(self):
        job = self.buy_on_quote()
        assert job["status"] == "pending", job
        assert [order["side"] for order in self.orders()] == ["buy"]
        gates = json.loads(self.rows("SELECT gates FROM automation_positions")[0]["gates"])
        assert gates["ok"] is True and gates["evaluated"] is True and gates["limits"] == "stock"
        assert gates["metrics"]["quote_age_ms"] == 1000

    def test_stale_print_blocks(self):
        self.assert_blocked(self.buy_on_quote(age_s=65), "Quote is 65.0s old; limit 5s.")

    def test_declared_delay_blocks_even_with_zero_delay_minutes(self):
        self.assert_blocked(self.buy_on_quote(delay=15, delay_minutes=0), "Quote is delayed 15 minutes.")

    def test_delayed_flag_blocks(self):
        self.assert_blocked(self.buy_on_quote(delayed=True), "Quote is marked delayed")

    def test_wide_spread_blocks(self):
        self.assert_blocked(self.buy_on_quote(bid=99.80, ask=100.20), "Spread 0.40% of mid exceeds 0.10%.")

    def test_crossed_quote_blocks(self):
        self.assert_blocked(self.buy_on_quote(bid=100.02, ask=99.98), "Crossed quote")

    def test_missing_bid_and_ask_block(self):
        self.assert_blocked(self.buy_on_quote(bid=None, ask=None), "Quote needs a positive bid and ask.")

    def test_no_stored_quote_blocks(self):
        self.assert_blocked(self.buy_on_quote(no_quote=True), "No Level 1 quote is stored for AAPL.")

    def test_gate_error_fails_closed_without_raising(self):
        with patch.object(pa.risk_rules, "entry_gates", side_effect=RuntimeError("boom")):
            self.assert_blocked(self.buy_on_quote(), "could not be checked (RuntimeError)")

    def reviewed_stale_buy(self, *, linked):
        run_id = self.start(mode="openai")["run"]["id"]
        if linked:
            with transaction(self.db) as connection:
                connection.execute("INSERT INTO sandbox_book VALUES ('live', 'paper-fingerprint', '{}')")
        trade(self.db, "AAPL", 100.0, GATE_NOW - timedelta(seconds=65))
        job_id = self.saved_buy_at(run_id, GATE_NOW, {"close": 100.0})
        with clock(GATE_NOW), patch.object(pa.option_strategy, "route",
                                           side_effect=AssertionError("routed a stale entry")):
            pa.apply_saved_decision(self.db, run_id, job_id, "dec-w8")
        row = self.job_row(job_id)
        assert row["status"] == "no_order", row
        assert "Level 1 quote gate" in row["reason"] and "Quote is 65.0s old" in row["reason"], row
        assert self.orders() == []

    def test_reviewed_local_buy_is_gated(self):
        self.reviewed_stale_buy(linked=False)

    def test_webull_routed_buy_is_gated_before_routing(self):
        self.reviewed_stale_buy(linked=True)

    def linked_buy_on_spread(self, bid, ask):
        """Prompt 87 A0-1: the linked branch passes the job interval, so the intraday 10 bps cap applies."""
        run_id = self.start(mode="openai", horizon="intraday", interval="15m")["run"]["id"]
        with transaction(self.db) as connection:
            connection.execute("INSERT INTO sandbox_book VALUES ('live', 'paper-fingerprint', '{}')")
        trade(self.db, "AAPL", 100.0, GATE_NOW - timedelta(seconds=1), bid=bid, ask=ask)
        job_id = self.saved_buy_at(run_id, GATE_NOW, {"close": 100.0})
        with clock(GATE_NOW), patch.object(pa.option_strategy, "route",
                                           side_effect=RuntimeError("router reached")) as route:
            try:
                pa.apply_saved_decision(self.db, run_id, job_id, "dec-w8")
            except RuntimeError:
                pass
        return route.called, self.job_row(job_id)

    def test_webull_routed_buy_clears_the_intraday_cap_at_7_bps(self):
        routed, row = self.linked_buy_on_spread(99.965, 100.035)
        assert routed, row

    def test_webull_routed_buy_is_refused_above_the_intraday_cap(self):
        routed, row = self.linked_buy_on_spread(99.925, 100.075)
        assert not routed and row["status"] == "no_order" and "exceeds 0.10%" in row["reason"], row


# --- Optional on_events seam (live verification tool) ---------------------------------------------------------

async def test_engine_loops_report_pass_events_to_an_optional_callback():
    from backend import automation_engine

    class Stop(Exception):
        pass

    async def one_pass(_seconds):
        raise Stop

    seen = []
    with patch.object(pa, "monitor_exits", return_value=[("P1", "closed")]), \
            patch.object(pa.asyncio, "sleep", one_pass):
        try:
            await pa.run_exit_engine("unused.sqlite3", on_events=seen.append)
        except Stop:
            pass
    engine = automation_engine.EntryEngine("unused.sqlite3")
    with patch.object(engine, "recover"), patch.object(engine, "selection_due", return_value=[]), \
            patch.object(engine, "claim_pass", return_value=([("run", "job", "pending")], [])), \
            patch.object(automation_engine.asyncio, "sleep", one_pass):
        try:
            await engine.run(on_events=seen.append)
        except Stop:
            pass
    assert seen == [[("P1", "closed")], [("run", "job", "pending")]]
