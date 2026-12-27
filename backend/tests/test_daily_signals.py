"""A completed daily signal trades once at the next regular open, and the pre-open re-seed keeps current states
(H1: C12, T14). Temporary database, recorded prints, mocked strategy states, no network."""

from datetime import UTC, datetime, timedelta
import json
from unittest.mock import patch

import pytest

from backend import (automation_engine, decisions, exits, paper, paper_automation as pa, run_pause, standing,
                     strategy_selection)
from backend.paper import process_live_account, stamp, transaction
from backend.tests.test_auto_horizon_and_overnight import _fresh_db, _seed_scorecard
from backend.tests.test_wave2_automation import trade
from backend.timeframes import EASTERN, session_bounds

MON, TUE, WED = (datetime(2026, 12, day, 14, 30, tzinfo=UTC) for day in (14, 15, 16))
CLOSE = timedelta(hours=6, minutes=30)
REAL_ATR = pa.risk_rules.average_true_range        # the ``desk`` fixture replaces it with a constant


class Desk:
    """One auto-selected SPY run on the swing/1d timeframe, driven by an explicit clock."""

    def __init__(self, db, interval="1d", horizon="swing"):
        self.db, self.at, self.state = db, MON + timedelta(minutes=30), -1
        _seed_scorecard(db, symbol="SPY", horizon=horizon, interval=interval, passed=True)
        self.run = pa.start_automation(db, pa.AutomationStart(
            legacy_mode=True,
            selection="auto", horizon_mode="auto", allow_overnight=True, book="live", interval="15m", ai_review=False,
            universe={"preset": "custom", "included": ["SPY"]}))["run"]["id"]
        with transaction(db) as c:
            c.execute("UPDATE paper_automation_runs SET started_at=?", (stamp(self.at),))
        standing.arm(db)
        self.engine = automation_engine.EntryEngine(db)

    def quote(self, price, at=None):
        trade(self.db, "SPY", price, at or self.at)

    def session(self, opened, price):
        """Prints through the end of one session, then its end-of-day checkpoint."""
        for minute in (0, 200, 389):
            self.quote(price, opened + timedelta(minutes=minute))

    def prepare(self, opened):
        self.at = opened - timedelta(minutes=10)
        standing.checkpoint(self.db, self.at)

    def claim(self, at, price=None):
        self.at = at
        if price:
            self.quote(price, at - timedelta(seconds=1))
        events, _ = self.engine.claim_pass(at)
        return [(event[2][:10], event[3]) for event in events]

    def rows(self, sql):
        with pa._reader(self.db) as c:
            return [dict(row) for row in c.execute(sql)]

    def signal(self):
        return json.loads(self.rows("SELECT signal_json FROM automation_signals")[0]["signal_json"])


@pytest.fixture
def desk(tmp_path):
    current = {}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            moment = current["desk"].at if "desk" in current else MON + timedelta(minutes=30)
            return moment if tz is None else moment.astimezone(tz)

    def state(spec, bars):
        return {"signal": current["desk"].state, "regime": "trend", "ready": True, "reasons": []}

    def build(**kwargs):
        current["desk"] = Desk(_fresh_db(tmp_path), **kwargs)
        return current["desk"]

    with patch.object(run_pause, "feasibility", lambda *a, **k: {"outcome": "feasible", "reasons": []}), \
            patch.object(pa.indicators, "evaluate_strategy", side_effect=state), \
            patch.object(strategy_selection, "is_expired", return_value=False), \
            patch.object(pa, "datetime", Clock), patch.object(decisions, "datetime", Clock), \
            patch.object(paper, "datetime", Clock), \
            patch.object(pa.risk_rules, "average_true_range", return_value=2.0):    # as with daily history cached (AS-5)
        yield build


def two_sessions(desk):
    """Monday closes bearish, Tuesday closes bullish."""
    desk.session(MON, 100)
    desk.prepare(TUE)
    assert desk.claim(TUE + timedelta(seconds=61), 100) == [("2026-12-14", "no_order")]
    desk.session(TUE, 101)
    desk.state = 1
    assert desk.claim(TUE + CLOSE + timedelta(seconds=5)) == []       # nothing can be bought at the close
    desk.prepare(WED)


def seed_daily_history(db, sessions):
    """``sessions`` cached SPY daily bars ending the session before Monday, each with a true range of 2."""
    days, day = [], MON.date()
    while len(days) < sessions:
        day -= timedelta(days=1)
        if session_bounds(day):
            days.append(day)
    with transaction(db) as c:
        for day in days:
            c.execute("""INSERT INTO history_bars (symbol, interval, ts_ms, open, high, low, close, volume, session, source,
                         adjusted, fetched_at_ms) VALUES ('SPY', '1d', ?, 100, 101, 99, 100, 1000000, 'regular', 'schwab',
                         1, 1)""", (int(datetime(day.year, day.month, day.day, tzinfo=EASTERN).timestamp() * 1000),))


@pytest.mark.parametrize("sessions, status", [(0, "no_order"), (12, "no_order"), (13, "pending")])
def test_cached_daily_history_warms_up_the_real_atr(desk, sessions, status):
    """ATR(14) needs 15 daily bars: the cached sessions plus Monday and Tuesday, which this run observed itself."""
    results = []
    desk = desk()
    seed_daily_history(desk.db, sessions)
    # A nested patch, not monkeypatch: an autouse fixture sets monkeypatch up before ``desk``, so its teardown would put
    # the fixture's constant ATR back after ``desk`` restored the real one, and the constant leaked into later tests.
    with patch.object(pa.risk_rules, "average_true_range",
                      side_effect=lambda *args: results.append(REAL_ATR(*args)) or results[-1]):
        two_sessions(desk)
        assert desk.claim(WED + timedelta(seconds=62), 101) == [("2026-12-15", status)]
    [reason] = [row["reason"] for row in desk.rows("SELECT reason FROM paper_automation_jobs WHERE candle LIKE '2026-12-15%'")]
    if status == "no_order":
        assert set(results) == {None}
        assert reason == "ATR is not ready yet, and this strategy was only tested with an ATR stop."
        assert desk.rows("SELECT * FROM paper_orders") == []
    else:                                       # 13 true ranges by Monday (12 of 2, Monday's 0), then Tuesday's 1
        assert results[-1] == pytest.approx((12 * 2 + 0 + 1) / 14)


def test_a_passing_swing_strategy_enters_once_at_the_next_open(desk, monkeypatch):
    monkeypatch.setattr("backend.costs.fill_friction", lambda *args, **kwargs: 0.0)   # H3 friction tested elsewhere
    desk = desk()
    two_sessions(desk)
    assert desk.signal().get("reseed") is None                        # yesterday's state is current: not wiped
    assert desk.claim(WED + timedelta(seconds=20), 103) == []         # opening quotes settle first
    [(candle, status)] = desk.claim(WED + timedelta(seconds=62), 103)
    assert (candle, status) == ("2026-12-15", "pending"), desk.rows("SELECT reason FROM paper_automation_jobs")
    assert desk.claim(WED + timedelta(seconds=64), 103) == []         # once
    desk.at = WED + timedelta(seconds=66)
    desk.quote(103)
    process_live_account(desk.db)
    pa.monitor_exits(desk.db, now=desk.at, option_quotes=lambda codes: {})
    [position] = desk.rows("SELECT * FROM automation_positions")
    assert (position["status"], float(position["entry_price"]), position["symbol"]) == ("open", 103.0, "SPY")
    [job] = desk.rows("SELECT * FROM paper_automation_jobs WHERE order_id IS NOT NULL")
    assert job["cutoff"] == stamp(WED)
    # Sized at the opening ask, inside the 20% position cap despite the gap.
    assert position["quantity"] * 103 <= 0.20 * 1000 * 1.0001


@pytest.mark.parametrize("later, filled", [(110, []), (100.2, ["100.2"])])
def test_a_daily_entry_never_fills_above_the_checked_limit(desk, later, filled):
    desk = desk()
    two_sessions(desk)
    assert desk.claim(WED + timedelta(seconds=62), 100) == [("2026-12-15", "pending")]
    [order] = desk.rows("SELECT order_type, trigger_price FROM paper_orders")
    assert order["order_type"] == "limit" and 100 < float(order["trigger_price"]) <= 100.6
    desk.at = WED + timedelta(seconds=66)
    desk.quote(110)
    process_live_account(desk.db)
    desk.at += timedelta(seconds=5)
    desk.quote(later)
    process_live_account(desk.db)
    assert [row["price"] for row in desk.rows("SELECT price FROM paper_fills")] == filled
    if not filled:                                                    # dropped once the decision has expired
        desk.at = WED + timedelta(minutes=6)
        pa.monitor_exits(desk.db, now=desk.at)
        assert desk.rows("SELECT status FROM paper_orders") == [{"status": "rejected"}]
        assert desk.rows("SELECT status FROM automation_positions") == [{"status": "cancelled"}]
        desk.quote(99)
        process_live_account(desk.db)
        assert desk.rows("SELECT price FROM paper_fills") == []


def test_a_bad_opening_quote_delays_the_entry_but_not_past_its_age_limit(desk):
    desk = desk()
    two_sessions(desk)
    assert desk.claim(WED + timedelta(seconds=70)) == []              # only Tuesday's quote: keep waiting
    assert desk.claim(WED + timedelta(seconds=100), 101) == [("2026-12-15", "pending")]


def test_no_fresh_quote_at_all_refuses_the_entry(desk):
    desk = desk()
    two_sessions(desk)
    assert desk.claim(WED + timedelta(seconds=181)) == [("2026-12-15", "no_order")]
    assert desk.rows("SELECT * FROM paper_orders") == []


def test_a_missed_open_is_not_traded_later(desk):
    desk = desk()
    two_sessions(desk)
    assert desk.claim(WED + timedelta(minutes=6), 101) == []


def test_a_run_started_after_the_close_does_not_trade_that_day(desk):
    desk = desk()
    two_sessions(desk)
    with transaction(desk.db) as c:
        c.execute("UPDATE paper_automation_runs SET started_at=?", (stamp(TUE + CLOSE + timedelta(hours=1)),))
    assert desk.claim(WED + timedelta(seconds=70), 101) == []


def test_data_that_stops_before_the_bell_is_not_a_daily_close(desk):
    desk = desk()
    two_sessions(desk)
    with transaction(desk.db) as c:
        c.execute("DELETE FROM observations WHERE source_time_ms>=? AND source_time_ms<?",
                  (int((TUE + timedelta(minutes=385)).timestamp() * 1000), int(WED.timestamp() * 1000)))
    assert desk.claim(WED + timedelta(seconds=70), 101) == []


def test_reseed_keeps_current_states_and_replaces_stale_ones(desk):
    desk = desk(interval="15m", horizon="intraday")
    record = {"strategy": "auto", "signal": -1, "interval": "15m"}

    def reseeded(candle, **changes):
        with transaction(desk.db) as c:
            c.execute("INSERT OR REPLACE INTO automation_signals VALUES (?,?,?,?,?)",
                      (desk.run, "SPY", candle, -1, json.dumps(dict(record, **changes))))
            run_pause._reseed_stale(c, desk.run, ["SPY"], "15m", TUE)
        return bool(desk.signal().get("reseed"))

    assert not reseeded("2026-12-14T20:45:00Z")                       # Monday's last 15m candle
    assert reseeded("2026-12-14T18:00:00Z")                           # data stopped mid-session
    assert reseeded("2026-12-11T20:45:00Z")                           # a session was missed
    assert not reseeded("2026-12-11T14:30:00Z", interval="1d")        # Friday's daily candle, recorded Monday
    assert reseeded("2026-12-10T14:30:00Z", interval="1d")


def test_first_intraday_candle_after_the_open_can_signal(desk):
    desk = desk(interval="15m", horizon="intraday")
    standing.checkpoint(desk.db, desk.at)
    desk.quote(100, MON + CLOSE - timedelta(minutes=15))
    desk.quote(100, MON + CLOSE - timedelta(minutes=1))
    desk.claim(MON + CLOSE + timedelta(seconds=2))
    assert desk.signal()["candle"] == "2026-12-14T20:45:00Z"
    desk.prepare(TUE)
    desk.quote(100.5, TUE)
    desk.quote(101, TUE + timedelta(minutes=14))
    desk.state = 1
    assert desk.claim(TUE + timedelta(minutes=15, seconds=3), 101) == [("2026-12-15", "pending")]
