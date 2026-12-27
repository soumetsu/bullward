"""Offline acceptance cases for the Prompt 93A automation boundary and exit rules."""

from datetime import UTC, date, datetime, timedelta
import json
from random import Random

import pytest

from backend import backtest, exits, indicators, live_automation, paper_automation as pa, risk, run_pause, signal_core, standing, sweep, venues
from backend.paper import stamp, transaction
from backend.tests.fake_webull import FakeWebull
from backend.tests.test_live_automation_schema import lot as live_lot, run as live_run
from backend.tests.test_live_execution_schema import account as live_account
from backend.tests.test_p87_selection import card, seed
from backend.tests.test_wave2_automation import trade
from backend.timeframes import session_bounds


@pytest.mark.parametrize("settings", [
    {"horizon": "scalp", "interval": "1m"},
    {"horizon": "intraday", "interval": "15m"},
    {"options": True},
    {"mixed": True, "options": True},
    {"exit_profile": exits.default_profile("scalp").to_dict()},
])
def test_legacy_trading_requires_explicit_opt_in(temp_db, settings):
    with pytest.raises(ValueError, match="require Legacy mode"):
        pa.start_automation(temp_db, pa.AutomationStart(**settings))
    for opt_in in ({"legacy_mode": True}, {"automation_mode": "legacy"}):
        state = pa.start_automation(temp_db, pa.AutomationStart(**settings, **opt_in))
        assert state["run"]["automation_mode"] == "legacy"
        assert state["legacy_mode"] is True


def test_active_defaults_to_daily_swing_and_resume_ignores_short_horizon_cards(temp_db, monkeypatch):
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    monkeypatch.delenv("INVEST_ALLOW_OVERNIGHT", raising=False)
    seed(temp_db, [card("ema_cross", horizon="scalp", interval="1m")])
    state = pa.start_automation(temp_db, pa.AutomationStart(mode="sma", symbol="AAPL"))
    assert (state["automation_mode"], state["horizon"], state["run"]["interval"]) == ("active", "swing", "1d")
    state = pa.start_automation(temp_db, pa.AutomationStart(selection="auto", ai_review=False, symbol="AAPL"))
    selection = state["symbols"][0]["selection"]
    assert (state["automation_mode"], selection["horizon"], selection["interval"]) == ("active", "swing", "1d")
    run_id = state["run"]["id"]
    with pa._reader(temp_db) as connection:
        cfg = dict(pa._settings(connection, run_id), interval=state["run"]["interval"])
        assert standing.settings(connection, run_id)[1]["automation_mode"] == "active"
    [(prepared, _)] = run_pause._reselect(temp_db, run_id, cfg, ["AAPL"], datetime(2026, 12, 18, 15, tzinfo=UTC))
    assert (prepared["horizon"], prepared["interval"]) == ("swing", "1d")
    with pytest.raises(ValueError, match="require Legacy mode"), transaction(temp_db) as connection:
        standing.record_version(connection, run_id, {"horizon": "scalp"}, datetime(2026, 12, 18, 15, tzinfo=UTC))


def stock_entry(db, submitted):
    broker = FakeWebull()
    broker.link(db)
    state = pa.start_automation(db, pa.AutomationStart(mode="sma", horizon="intraday", interval="15m",
                                                       legacy_mode=True, webull_paper=True))
    run_id = state["run"]["id"]
    with transaction(db) as connection:
        connection.execute("""INSERT INTO paper_automation_jobs (id,run_id,book,symbol,strategy,interval,candle,cutoff,status)
            VALUES ('job',?,'live','AAPL','sma','15m',?,?,'submitted')""", (run_id, stamp(submitted), stamp(submitted)))
        connection.execute("INSERT INTO tickets VALUES ('buy','live','AAPL','BUY',8,'100','submitted',?,'job')", (stamp(submitted),))
        pa._insert_position(connection, pa._run(connection, run_id), {"id": "job", "symbol": "AAPL"}, code="AAPL",
                            instrument="stock", venue="webull", quantity=8, entry_price=100,
                            plan=risk.build_exit_plan(100, stop_distance=2), sizing={}, gates={}, ref="buy")
    broker.orders["buy"] = dict(client_order_id="buy", code="AAPL", symbol="AAPL", option_symbol=None, instrument_type="EQUITY",
                                side="BUY", total_quantity="8", filled_quantity="0", filled_price=None, filled_time_at=None,
                                place_time_at=stamp(submitted), status="SUBMITTED")
    return broker, run_id


@pytest.mark.parametrize("day", [date(2026, 12, 18), date(2026, 11, 27)])
def test_working_stock_buy_is_cancelled_at_the_profile_deadline_on_normal_and_early_closes(temp_db, monkeypatch, day):
    _, close = session_bounds(day)
    cutoff = close - timedelta(minutes=10)
    broker, run = stock_entry(temp_db, cutoff - timedelta(minutes=4))
    monkeypatch.setattr(venues, "sandbox", broker)
    venues.track_orders(temp_db, cutoff - timedelta(seconds=1))
    assert broker.orders["buy"]["status"] == "SUBMITTED"
    assert pa.automation_state(temp_db, run)["flat"] is False
    venues.track_orders(temp_db, cutoff)
    assert broker.orders["buy"]["status"] == "CANCELLED"
    venues.refresh(temp_db, "live")
    pa.monitor_exits(temp_db, now=cutoff)
    assert pa.automation_state(temp_db, run)["flat"] is True


def test_cancel_in_flight_and_late_stock_fill_stay_nonflat(temp_db, monkeypatch):
    cutoff = session_bounds(date(2026, 12, 18))[1] - timedelta(minutes=10)
    broker, run = stock_entry(temp_db, cutoff - timedelta(minutes=4))
    pending = True

    def sandbox(path, params, body=None):
        if path == "orders/cancel":
            if pending:
                return {"accepted": True}
            broker.fill("buy", 3, "100.00")
        return broker(path, params, body)

    monkeypatch.setattr(venues, "sandbox", sandbox)
    venues.refresh(temp_db, "live")
    venues.track_orders(temp_db, cutoff)
    assert broker.orders["buy"]["status"] == "SUBMITTED"
    assert pa.automation_state(temp_db, run)["flat"] is False
    pending = False
    venues.track_orders(temp_db, cutoff + timedelta(seconds=5))
    state = pa.automation_state(temp_db, run)
    [position] = state["positions"]
    assert broker.orders["buy"]["status"] == "CANCELLED"
    assert (state["flat"], position["status"], position["quantity"]) == (False, "open", 3)


def test_daily_ratios_cash_and_tax_scenarios():
    equities = [110, 99, 108.9]
    expected = backtest.ratio_metrics([100, *equities], 252)
    daily = backtest.daily_ratio_metrics(equities, 100, cash_annual_rate=0)
    assert (daily["daily_sharpe"], daily["daily_sortino"]) == expected
    assert backtest.daily_ratio_metrics([110], 100)["daily_sharpe"] is None
    assert backtest.daily_ratio_metrics([110, 120], 100)["daily_sortino"] is None
    cash = backtest.cash_benchmark(1000, 50, "2025-01-01T00:00:00Z", "2026-01-01T06:00:00Z", annual_rate=0.045)
    assert cash["net_pnl"] == pytest.approx(45) and cash["beats"]
    scenarios = backtest.tax_scenarios(100, 0.35, 0.15)
    assert [scenarios["pre_tax_net_pnl"], scenarios["short_term"]["after_tax"], scenarios["ltcg"]["after_tax"]] == [100, 65, 85]


@pytest.fixture(scope="module")
def intraday_bars():
    rng = Random(0)
    bars, price = [], 100
    for offset in range(45):
        bounds = session_bounds(date(2026, 9, 1) + timedelta(days=offset))
        if not bounds:
            continue
        at, close_at = bounds
        while at < close_at:
            drift = 0.15 if 3 <= offset % 7 <= 4 else -0.07 if offset % 7 == 6 else 0
            close = price + drift + rng.uniform(-0.5, 0.5)
            bars.append(dict(timestamp=at.strftime("%Y-%m-%dT%H:%M:%SZ"), open=price, high=max(price, close) + 0.12,
                             low=min(price, close) - 0.12, close=close, volume=1000))
            price, at = close, at + timedelta(minutes=15)
    return bars


@pytest.mark.parametrize("family", sweep.HORIZON_FAMILIES["intraday"])
def test_intraday_regime_exit_parity_for_all_families(temp_db, monkeypatch, intraday_bars, family):
    profile = exits.ExitProfile(horizon="intraday", stop_atr=12, regime_exit=True)
    request = backtest.BacktestRequest(symbol="SPY", source="test", start=datetime(2026, 9, 1, tzinfo=UTC),
                                       end=datetime(2026, 10, 16, tzinfo=UTC), interval_minutes=15, strategy=family,
                                       horizon="intraday", exit_profile=profile.to_dict())
    simulation = backtest.simulate_bars(intraday_bars, request)
    assert set(simulation["regimes"][:27]) == {"unknown"}
    historical = next(row for row in simulation["trades"] if row["exit_reason"] == "regime_exit")
    entered = datetime.fromisoformat(historical["entry_time"])
    at = datetime.fromisoformat(historical["exit_signal_time"])
    signal_bar = (at - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert historical["exit_regime"] == "range"
    name = signal_core.resolve_strategy(family)
    member = {"strategy": name, "params": {"threshold": 28} if name == "adx" else None}
    record = signal_core.evaluate_strategies(bars=intraday_bars, candle=signal_bar, interval="15m",
                                              active=[member], first_is_edge=True).record
    assert record["exit_regime"] == historical["exit_regime"]
    matching = [bar for bar in intraday_bars if bar["timestamp"] <= signal_bar]
    assert indicators.exit_regimes(matching[-indicators.EXIT_REGIME_LOOKBACK:], latest_only=True) == [historical["exit_regime"]]
    entry = historical["entry_price"]
    initial = exits.open_state(profile, "long", entry, 5, 1.0)
    data = {"profile": profile.to_dict(), "state": initial.to_dict(), "atr": 1.0, "interval": "15m",
            "entry_candle": (entered - timedelta(minutes=15)).isoformat()}
    paper_id = pa.start_automation(temp_db, pa.AutomationStart(symbol="SPY", mode="sma", interval="15m", horizon="intraday",
                                                               legacy_mode=True))["run"]["id"]
    paper_plan = risk.build_exit_plan(entry, stop_distance=12)
    with transaction(temp_db) as db:
        pa._store_signal(db, paper_id, "SPY", record)
        pa._insert_position(db, pa._run(db, paper_id), {"id": None, "symbol": "SPY"}, code="SPY", instrument="stock",
                            venue="local", quantity=5, entry_price=entry, plan=paper_plan, sizing={}, gates={},
                            opened_at=stamp(entered), exit_state=data)
        paper_row = dict(db.execute("SELECT * FROM automation_positions WHERE run=?", (paper_id,)).fetchone())
        account = live_account(db)
        run_id = live_run(db, account)
        lot_id = live_lot(db, account, run_id, symbol="SPY", state="open", candle=data["entry_candle"],
                          bought=5, remaining=5, opened_at=stamp(entered), strategy=name, params=json.dumps(member["params"]),
                          exit_profile=json.dumps(profile.to_dict()), exit_state=json.dumps(data), session=entered.date().isoformat())
        live_row = db.execute("SELECT * FROM live_automation_lots WHERE id=?", (lot_id,)).fetchone()
        db.execute("INSERT INTO live_automation_signals (run, symbol, candle, record, updated_at) VALUES (?,'SPY',?,?,?)",
                   (run_id, signal_bar, json.dumps(record), stamp(at)))

    for bar in intraday_bars:
        start = datetime.fromisoformat(bar["timestamp"])
        if entered <= start < at:
            for offset, field in enumerate(("open", "high", "low", "close")):
                trade(temp_db, "SPY", bar[field], start + timedelta(seconds=offset))
    assert pa._evaluate_profile(temp_db, paper_row, at - timedelta(seconds=1))[0] is None
    monkeypatch.setattr(live_automation, "_now", lambda: at - timedelta(seconds=1))
    assert live_automation._judge(temp_db, {"id": run_id}, live_row)[0] is None
    paper_decision, _, _, paper_state, _ = pa._evaluate_profile(temp_db, paper_row, at)
    monkeypatch.setattr(live_automation, "_now", lambda: at)
    live_decision, live_row = live_automation._judge(temp_db, {"id": run_id}, live_row)
    assert paper_decision.reason == live_decision.reason == historical["exit_reason"]
    assert json.loads(paper_state)["exit_signal_time"] == json.loads(live_row["exit_state"])["exit_signal_time"] == historical["exit_signal_time"]
