"""Prompt 87 A: live entry rules. Session holds (D1), validated entry rule and exit profile (H2), correlated clusters
(D6, H4), the post-exit cooldown (C13) and the risk-level cleanup (T20, C1). Temporary databases, no network."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
import threading
import math
import random
import unittest
from unittest.mock import patch

from backend import exits, indicators, paper_automation as pa, risk, strategy_selection as sel, ticker_ranking, universe
from backend.backtest import signal_series, simulate_bars
from backend.horizons import horizon_request
from backend.paper import process_live_account, transaction
from backend.tests.test_strategy_selection import ClaimBase, SelectionCase
from backend.tests.test_wave2_automation import CLOCK, trade
from backend.timeframes import EASTERN, session_bounds

VALIDATED = exits.ExitProfile(horizon="scalp", stop_atr=2.0, trail_atr=3.0, signal_reversal=True, max_hold_bars=40)


class SessionHoldTests(unittest.TestCase):
    """D1: only swing-selected positions may stay open overnight."""

    def resolve(self, horizon, allow, profile=None):
        members = [{"strategy": "ema", "exit_profile": profile}]
        return pa._symbol_cfg({"horizon_mode": "auto", "allow_overnight": allow, "selection": "auto"},
                              selection={"horizon": horizon, "active": members})

    def test_scalp_and_intraday_always_flatten_at_the_session_end(self):
        card = replace(VALIDATED, flatten="none").to_dict()          # even if a stored card says otherwise
        for horizon in ("scalp", "intraday"):
            for allow in (True, False):
                for profile in (None, dict(card, horizon=horizon)):
                    with self.subTest(horizon=horizon, allow=allow, card=bool(profile)):
                        cfg = self.resolve(horizon, allow, profile)
                        self.assertEqual(cfg["exit_profile"]["flatten"], "session_close")
                        self.assertFalse(cfg["allow_overnight"])
                        self.assertIsNone(pa._overnight_refusal(cfg))

    def test_the_overnight_setting_still_decides_for_swing(self):
        held, closed = self.resolve("swing", True), self.resolve("swing", False)
        self.assertEqual((held["exit_profile"]["flatten"], held["allow_overnight"]), ("none", True))
        self.assertEqual((closed["exit_profile"]["flatten"], closed["allow_overnight"]), ("session_close", False))


class ExitProfileSourceTests(unittest.TestCase):
    """H2: the position is managed with the profile its scorecard was validated with."""

    def test_the_fired_strategys_profile_is_used_and_an_explicit_owner_profile_wins(self):
        other = replace(VALIDATED, stop_atr=1.25)
        selection = {"horizon": "scalp", "active": [{"strategy": "ema", "exit_profile": VALIDATED.to_dict()},
                                                    {"strategy": "macd", "exit_profile": other.to_dict()}]}
        auto = {"horizon_mode": "auto", "selection": "auto", "allow_overnight": True}
        self.assertEqual(pa._symbol_cfg(auto, selection=selection)["exit_profile"], VALIDATED.to_dict())
        self.assertEqual(pa._symbol_cfg(auto, selection=selection, strategy="macd")["exit_profile"], other.to_dict())
        pinned = {"horizon_mode": "pinned", "selection": "auto", "horizon": "scalp",
                  "exit_profile": exits.default_profile("scalp").to_dict()}
        self.assertEqual(pa._symbol_cfg(pinned, selection=selection)["exit_profile"], VALIDATED.to_dict())
        chosen = dict(pinned, exit_profile=replace(VALIDATED, stop_atr=4.0).to_dict())
        self.assertEqual(pa._symbol_cfg(chosen, selection=selection)["exit_profile"]["stop_atr"], 4.0)
        fixed = dict(pinned, selection=None)
        self.assertEqual(pa._symbol_cfg(fixed, selection=selection), fixed)

    def test_an_unusable_stored_profile_falls_back_to_the_horizon_default(self):
        for bad in ({"horizon": "scalp"}, {"horizon": "swing", "stop_atr": 2.0}, "junk"):
            cfg = pa._symbol_cfg({"horizon_mode": "auto", "allow_overnight": True},
                                 selection={"horizon": "scalp", "active": [{"strategy": "ema", "exit_profile": bad}]})
            self.assertEqual(cfg["exit_profile"], exits.default_profile("scalp").to_dict())


def scalp_bars(count=330, seed=11):
    """One regular session of 1m bars with swings large enough for several crossovers, all inside 15:30 ET."""
    rng, out, price = random.Random(seed), [], 100.0
    start = datetime(2026, 12, 15, 14, 30, tzinfo=UTC)
    for index in range(count):
        close = 100 + 2.2 * math.sin(index / 17) + 0.7 * math.sin(index / 6) + rng.gauss(0, 0.05)
        high, low = max(price, close) + 0.04, min(price, close) - 0.04
        out.append({"timestamp": (start + timedelta(minutes=index)).strftime("%Y-%m-%dT%H:%M:%SZ"), "open": price,
                    "high": high, "low": low, "close": close, "volume": 1000.0, "bid": None, "ask": None})
        price = close
    return out


class ParityTests(SelectionCase):
    """H2: the same bars through the backtest and through the live decision functions give the same trades."""

    PARAMS = {"short": 9, "long": 21}

    def backtest(self, bars, atr):
        _, _, votes = signal_series("ema_cross", bars, {"ema_cross": self.PARAMS})
        request = horizon_request("AAPL", "scalp", "1m", half_spread_bps=0, min_half_spread=0, slippage_bps=0,
                                  exec_delay_ms=0)
        run = simulate_bars(bars, request, {
            "primary": "ema_cross", "votes": {"ema_cross": votes}, "atrs": [atr] * len(bars),
            "exit_profile": VALIDATED.to_dict(), "live_rules": True})
        return [(t["entry_time"], t["exit_time"], t["exit_reason"].removesuffix("_gap")) for t in run["trades"]
                if t["exit_reason"] not in ("end_of_data", "end_of_test", "session_close")]

    def live(self, bars, atr):
        """claim_candle's enrichment, the frozen entry policy and the exit engine's profile evaluation, bar by bar."""
        member = {"strategy": "ema", "params": self.PARAMS, "entry_rule": "state", "exit_profile": VALIDATED.to_dict()}
        selection = {"status": "active", "horizon": "scalp", "interval": "1m", "active": [member]}
        cfg = {"horizon_mode": "auto", "selection": "auto", "allow_overnight": True, "allow_0dte": False}
        previous, held, pending, exited, trades, wait_exit = None, None, None, None, [], None

        def freeze(db_path, snapshot, cfg, *args, **kwargs):
            pa._freeze_entry_policy(snapshot["facts"], cfg)

        with patch.object(pa, "_finish_enrich", side_effect=freeze):
            for index, bar in enumerate(bars):
                start = datetime.fromisoformat(bar["timestamp"])
                end = start + timedelta(minutes=1)
                if wait_exit:                                   # a reversal exit routed after the last close
                    trades.append((held["opened"], bar["timestamp"], wait_exit))
                    held, wait_exit, exited = None, None, start + timedelta(seconds=1)
                if pending:                                     # the entry routed after the last close
                    profile = exits.ExitProfile.from_dict(pa._entry_cfg(cfg, pending)["exit_profile"])
                    state = exits.open_state(profile, "long", bar["open"], 100, atr)
                    held = {"opened": bar["timestamp"], "row": {
                        "run": "r", "symbol": "AAPL", "entry_strategy": "ema", "entry_params": json.dumps(self.PARAMS),
                        "quantity": 100, "high_water": bar["open"], "last_bar": None, "opened_at": start.isoformat(),
                        "exit_state": json.dumps({"profile": profile.to_dict(), "state": state.to_dict(), "atr": atr,
                                                  "interval": "1m", "entry_candle": pending["candle_timestamp"]})}}
                    pending = None
                facts = {"candle_timestamp": bar["timestamp"], "interval": "1m", "account": {"shares": 0}}
                positions = [{"id": "p", "strategy": "ema", "params": self.PARAMS, "status": "open",
                              "direction": "long", "profile": True}] if held else []
                record, crossover, _ = pa._enrich_auto(
                    self.db, {"facts": facts, "candles": bars[:index + 1], "missing": []}, cfg, selection=selection,
                    held=positions, previous=previous, options=False, level="balanced", live=True, exited_at=exited)
                previous = record
                if held:
                    with transaction(self.db) as connection:
                        connection.execute("DELETE FROM automation_signals")
                        connection.execute("INSERT INTO automation_signals VALUES ('r','AAPL',?,?,?)",
                                           (record["candle"], record["signal"], json.dumps(record)))
                    with patch.object(pa, "_new_bars", return_value=(None, [(bar, False)])):
                        decision, water, last, state, _ = pa._evaluate_profile(self.db, held["row"], end)
                    held["row"].update(high_water=water, last_bar=last, exit_state=state)
                    if decision and decision.reason == "signal_reversal":
                        wait_exit = decision.reason
                    elif decision:
                        trades.append((held["opened"], bar["timestamp"], decision.reason))
                        held, exited = None, end + timedelta(seconds=1 if decision.reason == "max_hold" else 0)
                elif crossover == "up" and index + 1 < len(bars):
                    pending = facts
        return trades

    def test_same_bars_give_the_same_entries_and_exits(self):
        with transaction(self.db) as connection:
            connection.execute("PRAGMA defer_foreign_keys = ON")
            connection.execute("""INSERT INTO paper_automation_runs (id, book, symbol, interval, strategy, short_window,
                               long_window, started_at, test_mode) VALUES ('r','live','AAPL','1m','auto',2,3,'t',0)""")
        bars, atr = scalp_bars(), 0.35
        expected, actual = self.backtest(bars, atr), self.live(bars, atr)
        self.assertGreaterEqual(len(expected), 5)
        self.assertGreaterEqual(len({reason for *_, reason in expected}), 2)
        self.assertEqual(actual[:len(expected)], expected)
        self.assertLessEqual(len(actual) - len(expected), 1)


class StateEntryTests(ClaimBase):
    def set_active(self, run_id, active, source="ai"):
        super().set_active(run_id, active, source)
        with transaction(self.db) as connection:
            for row in connection.execute("SELECT id, active_json FROM strategy_selections").fetchall():
                members = [dict(m, entry_rule="state") for m in json.loads(row[1])]
                connection.execute("UPDATE strategy_selections SET active_json=? WHERE id=?", (json.dumps(members), row[0]))
        sel._ACTIVE.clear()

    def test_a_flat_ticker_in_the_entry_state_enters_without_a_new_crossover(self):
        run_id = self.auto_run(["ema"], horizon=None)
        self.states = {"ema_cross": 0}
        self.assertEqual(self.claim(run_id, 5)["status"], "no_order")
        with transaction(self.db) as connection:       # the state turned bullish while no order was possible
            record = pa._previous_record(connection, run_id, "AAPL")
            record["variant_states"] = {key: 1 for key in record["variant_states"]}
            connection.execute("UPDATE automation_signals SET signal_json=?", (json.dumps(record),))
        self.states = {"ema_cross": 1}
        self.assertEqual(self.claim(run_id, 4)["status"], "pending")
        snapshot = json.loads(self.rows("SELECT snapshot_json FROM decision_snapshots ORDER BY rowid DESC")[0]["snapshot_json"])
        self.assertEqual(snapshot["facts"]["authorizing"]["entry_rule"], "state")

    def test_a_card_from_another_timeframe_never_authorizes_a_state_entry(self):
        run_id = self.auto_run(["ema"], horizon=None)
        self.states = {"ema_cross": 0}
        self.assertEqual(self.claim(run_id, 5)["status"], "no_order")
        with transaction(self.db) as connection:
            record = pa._previous_record(connection, run_id, "AAPL")
            record["variant_states"] = {key: 1 for key in record["variant_states"]}
            connection.execute("UPDATE automation_signals SET signal_json=?", (json.dumps(record),))
            id_, active = connection.execute("SELECT id, active_json FROM strategy_selections ORDER BY rowid DESC").fetchone()
            member, = json.loads(active)
            member["policy"] = {"scope": "rolling_rule", "instrument": "stock", "interval": "5m"}
            connection.execute("UPDATE strategy_selections SET active_json=? WHERE id=?", (json.dumps([member]), id_))
        sel._ACTIVE.clear()
        self.states = {"ema_cross": 1}
        self.assertEqual(self.claim(run_id, 4)["status"], "no_order")

    def test_the_fired_strategys_evidence_is_frozen_with_the_entry(self):
        run_id = self.auto_run(["ema"], horizon=None)
        policy = {"scope": "rolling_rule", "instrument": "stock", "interval": "1m", "generated_at": "t",
                  "published_variant": {"folds": 1, "trades": 4, "net_pnl": -3.0}}
        with transaction(self.db) as connection:
            id_, active = connection.execute("SELECT id, active_json FROM strategy_selections ORDER BY rowid DESC").fetchone()
            connection.execute("UPDATE strategy_selections SET active_json=? WHERE id=?",
                               (json.dumps([dict(m, policy=policy) for m in json.loads(active)]), id_))
        sel._ACTIVE.clear()
        self.states = {"ema_cross": 1}
        self.assertEqual(self.claim(run_id, 5)["status"], "pending")
        snapshot = json.loads(self.rows("SELECT snapshot_json FROM decision_snapshots ORDER BY rowid DESC")[0]["snapshot_json"])
        self.assertEqual(snapshot["facts"]["authorizing"]["policy"], policy)
        # An option bought on it is identifiable: the evidence says stock, the order says option.
        self.assertEqual(snapshot["facts"]["authorizing"]["policy"]["instrument"], "stock")

    def test_a_reseed_candle_and_a_new_variant_never_enter(self):
        run_id = self.auto_run(["ema"], horizon=None)
        self.states = {"ema_cross": 1, "macd": 1}
        with transaction(self.db) as connection:
            connection.execute("INSERT INTO automation_signals VALUES (?,?,?,?,?)",
                               (run_id, "AAPL", "2026-01-01T00:00:00Z", 0, json.dumps({"reseed": True, "signal": 0})))
        self.assertEqual(self.claim(run_id, 5)["status"], "no_order")
        self.set_active(run_id, ["macd"])
        self.assertEqual(self.claim(run_id, 4)["status"], "no_order")        # seeded on this candle
        self.assertEqual(self.claim(run_id, 3)["status"], "pending")         # the next completed bar may enter

    def test_reviewed_runs_offer_a_standing_state_once_per_session(self):
        run_id = self.auto_run(["ema"], ai_review=True, horizon=None)
        self.states = {"ema_cross": 1}
        self.assertEqual(self.claim(run_id, 5)["status"], "awaiting_capture")
        self.assertEqual(self.claim(run_id, 4)["status"], "no_order")        # no second paid review for the same state
        self.states = {"ema_cross": -1}
        self.claim(run_id, 3)
        self.states = {"ema_cross": 1}
        self.assertEqual(self.claim(run_id, 2)["status"], "awaiting_capture")   # a fresh crossover is new evidence


class WarmupTests(unittest.TestCase):
    """AS-5: the sweep skips an entry without a full ATR, so a live entry on that evidence is skipped too."""

    def entry(self, bars, **authorizing):
        candles = [{"timestamp": f"2026-12-15T15:{i:02d}:00Z", "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0}
                   for i in range(bars)]
        facts = {"close": 100.0, "candle_timestamp": candles[-1]["timestamp"], "interval": "1m", "symbol": "AAPL",
                 "account": {"cash": "10000", "value": "10000", "shares": 0}, "authorizing": authorizing}
        cfg = {"risk_overrides": {}, "exit_profile": VALIDATED.to_dict()}
        return pa._stock_entry({"facts": facts, "candles": candles}, cfg, "balanced")

    def test_a_validated_card_never_falls_back_to_a_percent_stop(self):
        policy = {"scope": "rolling_rule", "instrument": "stock", "interval": "1m"}
        quantity, reason = self.entry(5, policy=policy)
        self.assertEqual(quantity, 0)
        self.assertIn("ATR", reason)
        self.assertGreater(self.entry(30, policy=policy)[0], 0)
        self.assertGreater(self.entry(5)[0], 0)                                     # untested runs keep the fallback
        self.assertGreater(self.entry(5, policy=dict(policy, interval="5m"))[0], 0)      # so does another interval's card


class CooldownTests(ClaimBase):
    """C13: after an exit a ticker waits one full bar that starts after the exit, and at least five minutes."""

    def test_rule(self):
        exit_at = datetime(2026, 12, 15, 15, 2, 30, tzinfo=UTC)

        def ready(minutes, first):
            start = datetime(2026, 12, 15, 15, first, tzinfo=UTC)
            return risk.reentry_ready(exit_at, start, start + timedelta(minutes=minutes))
        self.assertEqual([ready(1, m) for m in (3, 6, 7)], [False, False, True])
        self.assertEqual([ready(15, m) for m in (0, 15)], [False, True])
        self.assertTrue(risk.reentry_ready(None, exit_at, exit_at))

    def test_the_wait_starts_when_the_exit_closed_not_when_it_was_submitted(self):
        run_id = self.auto_run(["ema"], horizon=None)
        self.states = {"ema_cross": 1}
        self.assertEqual(self.claim(run_id, 5)["status"], "pending")
        submitted, closed = self.now - timedelta(minutes=14), self.now - timedelta(minutes=7, seconds=30)
        with transaction(self.db) as connection:
            connection.execute("UPDATE automation_positions SET status='closed', exit_at=?, closed_at=?",
                               (submitted.isoformat(timespec="microseconds"), closed.isoformat(timespec="microseconds")))
            self.assertEqual(pa._last_exit(connection, "live", "AAPL", self.now), closed)
            job = {"id": "x", "run_id": run_id, "book": "live", "symbol": "AAPL", "interval": "1m"}
            outcomes = []
            for minutes_ago in (8, 7, 3):          # straddling the close, inside the five minutes, after them
                start = self.now - timedelta(minutes=minutes_ago)
                outcomes.append(bool(pa._cooldown_refusal(connection, "live", "AAPL", dict(
                    job, candle=start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    cutoff=(start + timedelta(minutes=1)).isoformat(timespec="microseconds")))))
        self.assertEqual(outcomes, [True, True, False])

    def test_entry_is_refused_inside_the_cooldown_and_allowed_after_it(self):
        run_id = self.auto_run(["ema"], horizon=None)
        self.states = {"ema_cross": 1}
        self.assertEqual(self.claim(run_id, 5)["status"], "pending")
        with transaction(self.db) as connection:
            closed = (self.now - timedelta(minutes=7, seconds=30)).isoformat(timespec="microseconds")
            connection.execute("UPDATE automation_positions SET status='closed', exit_at=?, closed_at=?", (closed, closed))
            connection.execute("UPDATE paper_orders SET status='rejected'")
            job = {"id": "x", "run_id": run_id, "book": "live", "symbol": "AAPL", "interval": "1m"}
            outcomes = {}
            for minutes_ago in (8, 7, 4, 3, 2):
                start = self.now - timedelta(minutes=minutes_ago)
                row = dict(job, candle=start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                           cutoff=(start + timedelta(minutes=1)).isoformat(timespec="microseconds"))
                outcomes[minutes_ago] = pa._cooldown_refusal(connection, "live", "AAPL", row)
            self.assertEqual([bool(outcomes[m]) for m in (8, 7, 4, 3, 2)], [True, True, True, False, False])
            self.assertIn("5 minutes", outcomes[7])
            self.assertIsNone(pa._cooldown_refusal(connection, "live", "MSFT", row))


def returns(seed, base=None, weight=0.0, count=300):
    rng = random.Random(seed)
    own = [rng.gauss(0, 0.01) for _ in range(count)]
    return {day: (weight * base[day] + (1 - weight) * value if base else value) for day, value in enumerate(own)}


class ClusterTests(unittest.TestCase):
    """D6: at most two open positions per correlated cluster. H4: the 0.90 overlap rule sees the same series."""

    def setUp(self):
        base = returns(1)
        self.series = {"AAA": base, "BBB": returns(2, base, 0.65), "CCC": returns(3, base, 0.65), "DDD": returns(4),
                       "INV": {day: -value for day, value in returns(5, base, 0.65).items()}}

    def refusal(self, symbol, held, series=None):
        return ticker_ranking.cluster_refusal(symbol, held, self.series if series is None else series)

    def test_the_third_correlated_position_is_refused(self):
        self.assertGreater(ticker_ranking.return_correlation(self.series["AAA"], self.series["BBB"]), 0.7)
        self.assertIsNone(self.refusal("BBB", ["AAA"]))
        self.assertIn("AAA, BBB", self.refusal("CCC", ["AAA", "BBB", "DDD"])["reason"])
        self.assertIsNone(self.refusal("DDD", ["AAA", "BBB"]))

    def test_a_strong_negative_correlation_counts(self):
        self.assertIsNotNone(self.refusal("INV", ["AAA", "BBB"]))

    def test_a_candidate_that_joins_two_separate_positions_is_counted_with_both(self):
        left, right = returns(20), returns(21)
        middle = {day: (left[day] + right[day]) / 2 for day in left}
        series = {"L": left, "R": right, "M": middle}
        self.assertLess(abs(ticker_ranking.return_correlation(left, right)), 0.3)
        self.assertLess(ticker_ranking.return_correlation(left, middle), 0.9)
        self.assertGreater(ticker_ranking.return_correlation(left, middle), 0.6)
        with patch.object(ticker_ranking, "CLUSTER_CORRELATION", 0.6):
            self.assertIsNotNone(self.refusal("M", ["L", "R"], series))

    def test_two_positions_on_one_underlying_use_two_slots(self):
        self.assertIsNone(self.refusal("SLV", ["GLD"], {}))
        self.assertIn("GLD (2)", self.refusal("SLV", ["GLD", "GLD"], {})["reason"])
        self.assertIsNotNone(self.refusal("CCC", ["AAA", "AAA"]))
        self.assertIsNotNone(self.refusal("GLD", ["GLD", "GLD"], {}))               # its own instruments count as well
        self.assertIsNotNone(self.refusal("GLD", ["GLD", "SLV"], {}))
        self.assertIsNone(self.refusal("DDD", ["AAA", "AAA"]))

    def test_without_history_only_the_correlated_curated_groups_are_assumed_linked(self):
        self.assertIsNotNone(self.refusal("NEM", ["GLD", "SLV"], {}))
        self.assertIsNone(self.refusal("XOM", ["JPM", "LLY"], {}))
        self.assertIsNone(self.refusal("ZZZ", ["GLD", "SLV"], {}))


class EntryRefusalCorrelationTests(ClaimBase):
    @staticmethod
    def sessions(count, before=None):
        day, out = (before or CLOCK.astimezone(EASTERN).date()), []
        while len(out) < count:
            day -= timedelta(days=1)
            if session_bounds(day):
                out.append(day)
        return out[::-1]

    def seed_history(self, series, days=320, before=None, skip=()):
        sessions = self.sessions(days, before)
        with transaction(self.db) as connection:
            for symbol, changes in series.items():
                price = 100.0
                for index, day in enumerate(sessions):
                    price *= 1 + changes[index]
                    if day in skip:
                        continue
                    ts = int(datetime(day.year, day.month, day.day, tzinfo=EASTERN).timestamp() * 1000)
                    connection.execute(
                        """INSERT INTO history_bars (symbol, interval, ts_ms, open, high, low, close, volume, session,
                           source, adjusted, fetched_at_ms) VALUES (?, '1d', ?, ?, ?, ?, ?, 1, 'regular', 'schwab', 1, 1)""",
                        (symbol, ts, price, price, price, price))

    def hold(self, *symbols):
        with transaction(self.db) as connection:
            for symbol in symbols:
                connection.execute("INSERT OR REPLACE INTO paper_positions VALUES ('live', ?, 5, '500')", (symbol,))

    def refusal(self, symbol):
        """Like a claim: history is read before the write transaction, never inside it."""
        pa._RETURNS.clear()
        pa._warm_returns(self.db, "live", symbol)
        statements = []
        with transaction(self.db) as connection:
            connection.set_trace_callback(statements.append)
            refusal = pa._entry_refusal(connection, "live", symbol)
            connection.set_trace_callback(None)
        self.assertFalse([sql for sql in statements if "FROM history_bars" in sql])
        return refusal

    def test_a_capped_portfolio_is_refused_without_reading_history(self):
        self.hold("AAA", "BBB", "CCC", "DDD", "EEE")
        with patch.object(pa, "_daily_returns", side_effect=AssertionError("history was read")):
            pa._warm_returns(self.db, "live", "FFF")
            with transaction(self.db) as connection:
                self.assertIn("position cap", pa._entry_refusal(connection, "live", "FFF"))

    def test_an_old_series_never_overrides_the_curated_groups(self):
        old = CLOCK.date() - timedelta(days=700)
        self.seed_history({s: returns(i, count=320) for i, s in enumerate(("GLD", "SLV", "NEM"))}, before=old)
        self.hold("GLD", "SLV")
        self.assertIn("correlated", self.refusal("NEM"))

    def test_only_one_session_returns_are_compared(self):
        base = returns(1, count=320)
        self.seed_history({"AAA": base})
        missing = self.sessions(320)[-10:-1:2]
        self.seed_history({"TWIN": base}, skip=missing)
        with pa._reader(self.db) as connection:
            pa._RETURNS.clear()
            series = pa._daily_returns(connection, ["AAA", "TWIN"], CLOCK)
        gone = {day.isoformat() for day in missing}
        after = {day.isoformat() for before, day in zip(self.sessions(320), self.sessions(320)[1:]) if before in missing}
        self.assertEqual(set(series["AAA"]) - set(series["TWIN"]), gone | after)
        for day, value in series["TWIN"].items():
            self.assertAlmostEqual(value, series["AAA"][day], places=9)

    def test_shares_and_a_contract_on_one_underlying_are_two_correlated_positions(self):
        self.hold("GLD")
        pa._warm_returns(self.db, "live", "SLV")    # AS2-2: callers read history before the write transaction
        managed = {"id": "p", "run": "r", "book": "live", "symbol": "GLD", "code": "GLD", "instrument": "stock",
                   "venue": "local", "quantity": 5, "entry_price": "100", "exit_plan": "{}", "created_at": "t",
                   "status": "open"}
        with transaction(self.db) as connection:
            connection.execute("PRAGMA defer_foreign_keys = ON")
            connection.execute(f"INSERT INTO automation_positions ({', '.join(managed)}) "
                               f"VALUES ({', '.join('?' * len(managed))})", tuple(managed.values()))
            self.assertIsNone(pa._entry_refusal(connection, "live", "SLV"))     # the same shares, reported twice
            connection.execute("INSERT INTO contracts (book, code, qty, basis) VALUES ('live','GLD270115C00400000',1,'1')")
            self.assertIn("GLD (2)", pa._entry_refusal(connection, "live", "SLV"))
            connection.execute("DELETE FROM automation_positions")

    def test_a_broker_reservation_placed_outside_the_app_counts_once(self):
        snapshot = {"position_details": [{"symbol": "GLD", "shares": 5}], "broker_orders": [
            {"code": "GLD270115C00400000", "side": "BUY", "status": "submitted", "ref": "a"}]}
        with patch.object(pa.venues, "linked", lambda *a: {"snapshot": json.dumps(snapshot)}):
            pa._warm_returns(self.db, "live", "SLV")
        with transaction(self.db) as connection, \
                patch.object(pa.venues, "linked", lambda *a: {"snapshot": json.dumps(snapshot)}):
            self.assertIn("GLD (2)", pa._entry_refusal(connection, "live", "SLV"))
            snapshot["broker_orders"][0]["code"] = "GLD"                       # an add to the same shares
            self.assertIsNone(pa._entry_refusal(connection, "live", "SLV"))

    def test_entry_uses_stored_daily_returns_for_overlap_and_clusters(self):
        base = returns(1, count=320)
        twin = {day: value * 1.01 for day, value in base.items()}
        self.seed_history({"AAA": base, "TWIN": twin, "BBB": returns(2, base, 0.65, 320),
                           "CCC": returns(3, base, 0.65, 320), "DDD": returns(4, count=320)})
        self.hold("AAA")
        self.assertIn("return correlation 1.00", self.refusal("TWIN"))       # H4: the series now reaches the check
        self.assertIsNone(self.refusal("BBB"))
        self.hold("BBB")
        self.assertIn("correlated", self.refusal("CCC"))                     # D6
        self.assertIsNone(self.refusal("DDD"))

    def test_a_holding_that_appears_after_the_warm_up_is_never_judged_without_its_history(self):
        """AS2-2: the warm-up read one holding; a second correlated holding appeared before the write transaction. The
        check must not fall back to the curated groups for it (that admitted a third correlated position)."""
        base = returns(1, count=320)
        self.seed_history({"AAA": base, "BBB": returns(2, base, 0.65, 320), "CCC": returns(3, base, 0.65, 320)})
        self.hold("AAA")
        pa._RETURNS.clear()
        pa._warm_returns(self.db, "live", "CCC")                              # reads AAA and CCC only
        self.hold("BBB")
        with transaction(self.db) as connection:
            self.assertIn("holdings changed", pa._entry_refusal(connection, "live", "CCC"))
        self.assertIn("correlated", self.refusal("CCC"))                     # the next warm-up reads BBB too

    def test_a_symbol_read_without_enough_history_still_uses_the_curated_groups(self):
        self.hold("GLD")
        pa._RETURNS.clear()
        with transaction(self.db) as connection:
            self.assertIn("holdings changed", pa._entry_refusal(connection, "live", "SLV"))
        self.assertIsNone(self.refusal("SLV"))       # read, too few closes: one curated neighbour is still allowed

    def test_an_entry_check_during_a_warm_up_never_sees_a_read_without_its_result(self):
        """AC4-2: each symbol's outcome is published in one assignment. An entry check that runs while the warm-up is
        storing the second correlated holding refuses both before and after that store; it never admits."""
        base = returns(1, count=320)
        self.seed_history({"AAA": base, "BBB": returns(2, base, 0.65, 320), "CCC": returns(3, base, 0.65, 320)})
        self.hold("AAA", "BBB")
        pa._RETURNS.clear()
        with pa._reader(self.db) as connection:
            pa._daily_returns(connection, ["AAA", "CCC"], CLOCK)
        seen = []
        test = self

        def check():
            with transaction(test.db) as connection:
                return pa._entry_refusal(connection, "live", "CCC")

        class Interleave(dict):
            def __setitem__(self, key, value):
                if key[1] == "BBB":
                    seen.append(check())
                super().__setitem__(key, value)
                if key[1] == "BBB":
                    seen.append(check())

        with patch.object(pa, "_RETURNS", Interleave(pa._RETURNS)):
            with pa._reader(self.db) as connection:
                pa._daily_returns(connection, ["BBB"], CLOCK)
        self.assertEqual(len(seen), 2)
        self.assertIn("holdings changed", seen[0])
        self.assertIn("correlated", seen[1])

    def test_an_older_thin_read_never_replaces_a_newer_series_in_either_order(self):
        """AC5-2: two warm-ups race on BBB. The older one found too little history; the newer one, after a download,
        found a full series. Whichever publishes last, the complete series stays and the third entry is refused."""
        base = returns(1, count=320)
        self.seed_history({"AAA": base, "CCC": returns(3, base, 0.65, 320)})
        self.hold("AAA", "BBB")
        test = self

        def check():
            with transaction(test.db) as connection:
                return pa._entry_refusal(connection, "live", "CCC")

        def download():
            test.seed_history({"BBB": returns(2, base, 0.65, 320)})

        for thin_last in (True, False):
            with self.subTest(thin_last=thin_last):
                with transaction(self.db) as connection:
                    connection.execute("DELETE FROM history_bars WHERE symbol='BBB'")
                pa._RETURNS.clear()
                with pa._reader(self.db) as connection:
                    pa._daily_returns(connection, ["AAA", "CCC"], CLOCK)
                if thin_last:
                    class Paused:
                        """The older read has found too little and stalls before taking the publish lock; meanwhile
                        the newer read (after a download) publishes the full series under that lock."""
                        def __init__(self):
                            self.lock, self.fired = threading.Lock(), False

                        def __enter__(self):
                            if not self.fired:
                                self.fired = True
                                download()
                                with pa._reader(test.db) as other:
                                    test.assertIn("BBB", pa._daily_returns(other, ["BBB"], CLOCK))
                            self.lock.acquire()

                        def __exit__(self, *exc):
                            self.lock.release()

                    with patch.object(pa, "_RETURNS_LOCK", Paused()):
                        with pa._reader(self.db) as connection:
                            pa._daily_returns(connection, ["BBB"], CLOCK)
                    self.assertIn("correlated", check())
                else:
                    with pa._reader(self.db) as connection:
                        pa._daily_returns(connection, ["BBB"], CLOCK)          # thin first
                    download()
                    with pa._reader(self.db) as connection:
                        self.assertIn("BBB", pa._daily_returns(connection, ["BBB"], CLOCK))
                    self.assertIn("correlated", check())

    def test_a_thin_read_from_before_an_eviction_is_never_trusted(self):
        """AC6-1: the older read found BBB thin and stalled before publishing. Meanwhile a newer read published BBB's full
        series and an eviction cleared it. The stale thin result must not become trusted; BBB stays unread."""
        base = returns(1, count=320)
        self.seed_history({"AAA": base, "CCC": returns(3, base, 0.65, 320)})
        self.hold("AAA", "BBB")
        test = self
        pa._RETURNS.clear()
        with pa._reader(self.db) as connection:
            pa._daily_returns(connection, ["AAA", "CCC"], CLOCK)

        class Paused:
            def __init__(self):
                self.lock, self.fired = threading.Lock(), False

            def __enter__(self):
                if not self.fired:
                    self.fired = True
                    test.seed_history({"BBB": returns(2, base, 0.65, 320)})
                    with pa._reader(test.db) as other:
                        test.assertIn("BBB", pa._daily_returns(other, ["BBB"], CLOCK))
                        with patch.object(pa, "_RETURNS_MAX", len(pa._RETURNS)):
                            pa._daily_returns(other, ["NEWER"], CLOCK)        # a full cache clears on this store
                        test.assertNotIn((pa._database_name(other), "BBB"), pa._RETURNS)
                        pa._daily_returns(other, ["AAA", "CCC"], CLOCK)       # the other symbols are warmed again
                self.lock.acquire()

            def __exit__(self, *exc):
                self.lock.release()

        with patch.object(pa, "_RETURNS_LOCK", Paused()):
            with pa._reader(self.db) as connection:
                pa._daily_returns(connection, ["BBB"], CLOCK)
        with transaction(self.db) as connection:
            self.assertIn("holdings changed", pa._entry_refusal(connection, "live", "CCC"))   # BBB stays unread
        self.assertIn("correlated", self.refusal("CCC"))

    def test_cache_eviction_fails_closed_until_the_next_warm_up(self):
        base = returns(1, count=320)
        self.seed_history({"AAA": base, "BBB": returns(2, base, 0.65, 320), "CCC": returns(3, base, 0.65, 320)})
        self.hold("AAA", "BBB")
        pa._RETURNS.clear()
        with patch.object(pa, "_RETURNS_MAX", 3):
            with pa._reader(self.db) as connection:
                pa._daily_returns(connection, ["AAA", "OLDER", "ANOTHER"], CLOCK)
            pa._warm_returns(self.db, "live", "CCC")                         # storing BBB evicts AAA
            with transaction(self.db) as connection:
                self.assertIn("holdings changed", pa._entry_refusal(connection, "live", "CCC"))
            pa._warm_returns(self.db, "live", "CCC")
            with transaction(self.db) as connection:
                self.assertIn("correlated", pa._entry_refusal(connection, "live", "CCC"))

    def test_history_reads_are_bounded_and_cached_for_the_day(self):
        self.seed_history({"AAA": returns(1, count=320)})
        pa._RETURNS.clear()
        with transaction(self.db) as connection:
            first = pa._daily_returns(connection, ["AAA", "NONE"], CLOCK)
            self.assertLessEqual(len(first["AAA"]), ticker_ranking.CLUSTER_LOOKBACK_DAYS)
            self.assertNotIn("NONE", first)
            connection.execute("DELETE FROM history_bars")
            self.assertEqual(pa._daily_returns(connection, ["AAA"], CLOCK), first)
            self.assertEqual(pa._daily_returns(connection, ["AAA"], CLOCK + timedelta(days=1)), {})


class MetalsAndRiskLevelTests(unittest.TestCase):
    def test_metals_follow_equal_focus_input_order_and_respect_high_focus(self):
        self.assertEqual({universe.default_focus_for(s) for s in universe.CURATED_SYMBOLS}, {"normal"})
        self.assertEqual(universe.prioritize_symbols(["SPY", "GLD"]), ["SPY", "GLD"])
        self.assertEqual(universe.prioritize_symbols(["GLD", "SPY"]), ["GLD", "SPY"])
        self.assertEqual(universe.prioritize_symbols(["GLD", "SPY"], focus_map={"SPY": "high"}), ["SPY", "GLD"])

    def test_every_risk_level_checks_opposition_and_no_dead_switches_remain(self):
        for level, profile in risk.RISK_PROFILES.items():
            self.assertTrue(profile.require_no_opposition, level)
            self.assertFalse({"allow_pyramiding", "require_favorable_regime"} & set(profile.to_dict()))
        decide = pa.auto_decision({"ema": "up", "rsi": None}, ["ema", "rsi"], states={"ema": 1, "rsi": -1},
                                  regimes={}, risk_level="aggressive")
        self.assertEqual((decide["direction"], decide["skip_category"]), (None, "opposing_active_state"))

    def test_aggressive_text_and_exit_profile_say_what_really_changes(self):
        profile = exits.default_profile("intraday")
        self.assertEqual(exits.risk_adjusted_profile(profile, "aggressive"), profile)
        self.assertNotIn("10", exits.risk_adjusted_profile.__doc__.split("aggressive")[-1][:200])
        self.assertIn("1.5%", risk.POLICIES["aggressive"])


if __name__ == "__main__":
    unittest.main()
