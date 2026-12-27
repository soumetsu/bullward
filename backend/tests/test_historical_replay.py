"""The historical behavioral replay on synthetic bars: causal decisions, next-open fills, stops, costs and reporting."""
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
import json
import math
import sqlite3

import pytest

from backend import exits, historical_replay, news_store, universe
from backend.backtest import daily_ratio_metrics
from backend.database import migrate_database
from backend.historical_replay import ReplayData, ReplayError, Scenario, adverse_at, load_data, replay, run_scenarios
from backend.timeframes import session_bounds
from scripts import behavioral_replay

START = date(2025, 2, 3)                        # a Monday; the next FOMC decision is March 19
FREE = Scenario(cost_multiplier=0)              # no spread or slippage; the regulatory sell fees stay
PROFILE = {"horizon": "swing", "stop_atr": 2.0, "flatten": "none"}


def sessions(count, start=START):
    found, day = [], start
    while len(found) < count:
        if session_bounds(day):
            found.append(day)
        day += timedelta(days=1)
    return found


def bar(day, open_=100.0, high=None, low=None, close=None):
    close = open_ if close is None else close
    return {"timestamp": session_bounds(day)[0].strftime("%Y-%m-%dT%H:%M:%SZ"), "open": open_, "close": close,
            "high": max(open_, close) if high is None else high, "low": min(open_, close) if low is None else low,
            "volume": 1_000_000.0}


def series(*prices, start=START):
    """One bar per item: a flat price or (open, high, low, close)."""
    return [bar(day, *(price if isinstance(price, tuple) else (price,)))
            for day, price in zip(sessions(len(prices), start), prices)]


def data(bars, **extra):
    days = sorted(date.fromisoformat(item["timestamp"][:10]) for rows in bars.values() for item in rows)
    return ReplayData(bars, extra.pop("start", days[0]), extra.pop("end", days[-1]), **extra)


def entry(symbol="AAPL", quantity=100, stop_distance=5.0, sleeve="momentum", **extra):
    return {"symbol": symbol, "sleeve": sleeve, "quantity": quantity, "stop_distance": stop_distance,
            "exit_profile": PROFILE, "min_hold_until": None, "event_status": "verified_clear", **extra}


def answer(label="risk_on", **parts):
    return {"macro_regime": {"label": label}, "entries": [], "exits": [], "skipped": [], "defensive_allocation": None,
            "open_stop_risk_pct": 0.0, "stop_risk_cap_pct": 0.05, **parts}


class Script:
    """An evaluator that answers per session number and keeps what it was shown."""

    def __init__(self, *replies, otherwise=None):
        self.replies, self.otherwise, self.calls = replies, otherwise or answer(), []

    def __call__(self, **seen):
        self.calls.append(seen)
        index = len(self.calls) - 1
        return self.replies[index] if index < len(self.replies) and self.replies[index] is not None else self.otherwise


def sell_fee(quantity, price):
    return quantity * price * 27.8 / 1_000_000 + min(0.000166 * quantity, 8.30)


# ---- timing

def test_the_evaluator_sees_only_bars_up_to_the_close_of_its_session():
    script = Script()
    replay(data({"AAPL": series(1, 2, 3, 4), "SPY": series(5, 6, 7, 8)}), FREE, evaluator=script, config="the config")
    assert [[item["close"] for item in call["bars_by_symbol"]["AAPL"]] for call in script.calls] == [
        [1], [1, 2], [1, 2, 3]]                                   # nothing is decided after the last close
    for call, day in zip(script.calls, sessions(3)):
        assert call["as_of"] == session_bounds(day)[1]
        assert (call["config"], call["equity"], call["cash"], call["working_buy_risk"]) == (
            "the config", 100_000, 100_000, 0)


def test_changing_the_future_does_not_change_earlier_decisions():
    def curve(last):
        script = Script(answer(entries=[entry()]))
        result = replay(data({"AAPL": series(100, 101, 102, last)}), evaluator=script)
        return [(point["date"], point["equity"]) for point in result["curve"][:3]], [
            {**call, "bars_by_symbol": json.dumps(call["bars_by_symbol"])} for call in script.calls]
    assert curve(500) == curve((60, 61, 1, 2))


def test_warm_up_bars_reach_the_evaluator_and_the_window_is_bounded(monkeypatch):
    monkeypatch.setattr(historical_replay, "LOOKBACK_BARS", 3)
    script = Script()
    result = replay(data({"AAPL": series(1, 2, 3, 4, 5, 6)}, start=sessions(4)[-1]), FREE, evaluator=script)
    assert [[item["close"] for item in call["bars_by_symbol"]["AAPL"]] for call in script.calls] == [[2, 3, 4], [3, 4, 5]]
    assert result["period"]["sessions"] == 3


def test_an_entry_fills_at_the_next_open_with_modeled_costs():
    script = Script(answer(entries=[entry(quantity=100)]))
    result = replay(data({"AAPL": series(100, (110, 112, 109, 111), 111)}), evaluator=script)
    half, slip = 110 * 0.6 / 10_000, 110 / 10_000                  # the AAPL profile of backend/costs.py
    held = script.calls[1]["open_positions"]["AAPL"]
    assert held["entry_price"] == pytest.approx(110 + half + slip)
    assert held["stop_price"] == pytest.approx(105 + half + slip)
    assert (held["quantity"], held["initial_risk"], held["scaled_out"], held["break_even_active"]) == (100, 5.0, False, False)
    assert held["opened_at"] == session_bounds(sessions(2)[1])[0].strftime("%Y-%m-%dT%H:%M:%SZ")
    assert script.calls[1]["cash"] == pytest.approx(100_000 - 100 * (110 + half + slip))
    metrics = result["metrics"]
    assert metrics["costs"] == pytest.approx({"spread_cost": 100 * half, "slippage_cost": 100 * slip, "fees": 0})
    assert metrics["net_pnl"] == pytest.approx(100 - 100 * (half + slip))
    assert metrics["cost_drag_pct"] == pytest.approx(metrics["total_costs"] / 100 * 100)


def test_an_exit_fills_at_the_next_open_and_charges_the_sell_fees():
    script = Script(answer(entries=[entry()]), None, answer(exits=[{"symbol": "AAPL", "reason": "momentum_rank_exit"}]))
    result = replay(data({"AAPL": series(100, 100, 103, (104, 109, 103, 108), 108)}), FREE, evaluator=script)
    [trade] = result["trades"]
    assert (trade["exit_price"], trade["reason"], trade["quantity"]) == (104, "momentum_rank_exit", 100)
    assert trade["net_pnl"] == pytest.approx(400 - sell_fee(100, 104))
    assert trade["r_multiple"] == pytest.approx(trade["net_pnl"] / 500)
    assert trade["gross_pnl"] == pytest.approx(400)
    assert result["metrics"]["ending_equity"] == pytest.approx(100_000 + trade["net_pnl"])


def test_orders_without_a_next_bar_lapse_or_wait():
    days = sessions(5)
    halted = [bar(days[0]), bar(days[1]), bar(days[4], 90)]       # no AAPL bars on the third and fourth session
    script = Script(answer(entries=[entry("MSFT")]), answer(entries=[entry()]))
    result = replay(data({"SPY": series(*[100] * 5), "AAPL": halted, "MSFT": [bar(days[0]), bar(days[2])]}), FREE,
                    evaluator=script)
    assert result["counts"] == {"entries_without_a_next_bar": 2}
    script = Script(answer(entries=[entry(stop_distance=50.0)]), answer(exits=[{"symbol": "AAPL", "reason": "adverse_news"}]))
    result = replay(data({"SPY": series(*[100] * 5), "AAPL": halted}), FREE, evaluator=script)
    assert [(trade["exit_price"], trade["closed_at"][:10]) for trade in result["trades"]] == [(90, days[4].isoformat())]


# ---- stops

@pytest.mark.parametrize("second, price", [
    ((100, 120, 94, 118), 95),                                    # both the high and the stop: the stop comes first
    ((90, 91, 89, 90), 90),                                       # a gap through the stop fills at the open
])
def test_the_hard_stop_is_checked_first_and_a_gap_fills_at_the_open(second, price):
    result = replay(data({"AAPL": series(100, 100, second, 118)}), FREE, evaluator=Script(answer(entries=[entry()])))
    [trade] = result["trades"]
    assert (trade["reason"], trade["exit_price"]) == ("hard_stop", price)
    assert result["exit_reasons"] == {"hard_stop": 1}


def test_a_stop_works_on_the_entry_day_despite_the_minimum_hold():
    result = replay(data({"AAPL": series(100, (100, 101, 94, 100), 100)}), FREE, evaluator=Script(answer(entries=[entry()])))
    assert [(trade["reason"], trade["opened_at"][:10] == trade["closed_at"][:10]) for trade in result["trades"]] == [
        ("hard_stop", True)]


def test_a_break_even_stop_moved_by_a_bar_protects_only_later_bars():
    profile = {**PROFILE, "breakeven_after_r": 1.0}
    script = Script(answer(entries=[entry(exit_profile=profile)]))
    # The second session reaches +1R and also trades below the entry; only the next one can hit the new stop.
    result = replay(data({"AAPL": series(100, (100, 106, 97, 104), (104, 104, 99, 101), 101)}), FREE, evaluator=script)
    assert script.calls[1]["open_positions"]["AAPL"]["stop_price"] == 100
    assert script.calls[1]["open_positions"]["AAPL"]["break_even_active"] is True
    assert [(trade["reason"], trade["exit_price"]) for trade in result["trades"]] == [("break_even_stop", 100)]


def test_a_trailing_stop_uses_the_atr_known_at_the_close():
    profile = {**PROFILE, "trail_atr": 1.0}
    warm = [(100, 101, 99, 100)] * 16                             # ATR 2
    script = Script(answer(entries=[entry(exit_profile=profile)]))
    days = series(*warm, (100, 101, 99, 100), (103, 104, 102, 103), (103, 103, 90, 91), 91)
    result = replay(data({"AAPL": days}, start=sessions(16)[-1]), FREE, evaluator=script)
    atr = script.calls[2]["open_positions"]["AAPL"]["atr"]
    assert atr == pytest.approx((2 * 13 + 4) / 14)
    [trade] = result["trades"]
    assert (trade["reason"], trade["exit_price"]) == ("trailing_stop", pytest.approx(104 - atr))


def test_targets_and_scale_outs_of_the_profile_are_left_to_the_evaluator():
    profile = {**PROFILE, "target_atr": 1.0, "scale_out": [[1.0, 0.5]], "max_hold_bars": 1, "signal_reversal": True}
    script = Script(answer(entries=[entry(exit_profile=profile)]), None,
                    answer(exits=[{"symbol": "AAPL", "reason": "scale_out", "quantity": 40}]))
    result = replay(data({"AAPL": series(100, 100, (100, 130, 100, 120), 120, 120)}), FREE, evaluator=script)
    assert result["trades"] == [] and result["exit_reasons"] == {"scale_out": 1}
    held = script.calls[3]["open_positions"]["AAPL"]
    assert (held["quantity"], held["scaled_out"]) == (60, True)
    assert result["metrics"]["net_pnl"] == pytest.approx(2000 - sell_fee(40, 120))


# ---- the 24-hour minimum hold

@pytest.mark.parametrize("extra, held_back", [
    ({"reason": "momentum_rank_exit"}, True), ({"reason": "momentum_rank_exit", "override_min_hold": True}, False),
    ({"reason": "adverse_news"}, False), ({"reason": "hard_stop"}, False)])
def test_signal_exits_respect_the_minimum_hold(extra, held_back):
    until = session_bounds(sessions(4)[3])[0].isoformat()
    script = Script(answer(entries=[entry(min_hold_until=until)]), answer(exits=[{"symbol": "AAPL", **extra}]))
    result = replay(data({"AAPL": series(*[100] * 5)}), FREE, evaluator=script)
    assert (len(result["trades"]), result["counts"].get("exits_held_back_by_minimum_hold", 0)) == (
        (0, 1) if held_back else (1, 0))


def test_the_minimum_hold_is_never_shorter_than_24_hours():
    script = Script(answer(entries=[entry(min_hold_until="2025-01-01T00:00:00Z")]))
    replay(data({"AAPL": series(100, 100, 100)}), FREE, evaluator=script)
    held = script.calls[1]["open_positions"]["AAPL"]
    assert news_store.moment(held["min_hold_until"]) - news_store.moment(held["opened_at"]) == timedelta(hours=24)


# ---- cash and the defensive fund

def test_entries_never_spend_more_than_the_cash():
    script = Script(answer(entries=[entry(quantity=700), entry("MSFT", quantity=700)]))
    result = replay(data({"AAPL": series(100, 100, 100), "MSFT": series(100, 100, 100)}), evaluator=script)
    positions = script.calls[1]["open_positions"]
    assert positions["AAPL"]["quantity"] == 700 and positions["MSFT"]["quantity"] == 299
    assert script.calls[1]["cash"] >= 0 and result["counts"]["entries_cut_by_cash"] == 1


def test_the_defensive_target_is_traded_as_a_difference_in_both_directions():
    def target(quantity):
        return answer("risk_off", defensive_allocation={"symbol": "SGOV", "target_weight": 0.5, "quantity": quantity,
                                                        "entry_price": 100.0},
                      entries=[entry("SGOV", quantity=quantity, sleeve="defensive")])       # the duplicate is ignored
    script = Script(target(300), target(500), target(200), target(200))
    result = replay(data({"SGOV": series(*[100] * 6)}), FREE, evaluator=script)
    assert [call["open_positions"].get("SGOV", {}).get("quantity") for call in script.calls] == [None, 300, 500, 200, 200]
    assert result["exit_reasons"] == {"defensive_rebalance": 1}
    assert result["metrics"]["turnover"] == pytest.approx(80_000 / 100_000, rel=1e-3)
    held = script.calls[1]["open_positions"]["SGOV"]
    assert (held["sleeve"], held["stop_price"], held["initial_risk"]) == ("defensive", None, None)


def test_a_defensive_fund_without_bars_is_counted_and_not_bought():
    reply = answer(defensive_allocation={"symbol": "SGOV", "target_weight": 0.5, "quantity": 500, "entry_price": 100.0})
    result = replay(data({"AAPL": series(100, 100, 100)}), FREE, evaluator=Script(otherwise=reply))
    assert result["counts"] == {"defensive_fund_without_bars": 2} and result["open_at_end"] == []


def test_sleeve_entries_take_the_cash_before_the_defensive_fund():
    script = Script(answer(defensive_allocation={"symbol": "SGOV", "target_weight": 1.0, "quantity": 1000, "entry_price": 100.0},
                           entries=[entry(quantity=600)]))
    replay(data({"SGOV": series(100, 100, 100), "AAPL": series(100, 100, 100)}), FREE, evaluator=script)
    assert {symbol: held["quantity"] for symbol, held in script.calls[1]["open_positions"].items()} == {
        "AAPL": 600, "SGOV": 400}


# ---- events and news

def test_the_blackout_is_checked_for_the_session_of_the_fill():
    days = series(*[100] * 6, start=date(2025, 3, 12))            # the FOMC decision is on Wednesday, March 19
    script = Script()
    replay(data({"AAPL": days, "SPY": days}, earnings={"AAPL": ["2025-05-01"]}), FREE, evaluator=script)
    statuses = [call["event_statuses"] for call in script.calls]
    assert [status["AAPL"]["status"] for status in statuses[:3]] == ["verified_clear", "verified_clear", "blocked_fomc"]
    assert {status["SPY"]["status"] for status in statuses} == {"verified_clear"}


def test_unknown_earnings_are_reported_as_unavailable_and_skips_are_counted():
    skipped = [{"symbol": "AAPL", "sleeve": "momentum", "reason": "event_blackout", "event_status": "blocked_fomc"},
               {"symbol": "MSFT", "sleeve": "momentum", "reason": "event_blackout", "event_status": "blocked_earnings"},
               {"symbol": "NVDA", "sleeve": "momentum", "reason": "stop_risk_cap", "event_status": "calendar_unavailable"}]
    script = Script(answer(skipped=skipped))
    result = replay(data({"AAPL": series(100, 100, 100)}), FREE, evaluator=script)
    assert script.calls[0]["event_statuses"]["AAPL"]["status"] == "calendar_unavailable"
    assert result["event_checks"] == {"calendar_unavailable": 2}
    assert result["blackout_skips"] == {"fomc": 1, "earnings": 1, "total": 2, "calendar_unavailable": 1}
    assert result["skips"] == {"event_blackout": 2, "stop_risk_cap": 1}


def verdict(at, bad=True):
    return at, bad, {"verdict": "adverse" if bad else "supports", "materiality": "material", "as_of_utc": at.isoformat(),
                     "summary": "Outlook cut.", "source": "news_verdicts"}


def test_a_verdict_acts_from_its_own_time_until_it_expires_or_is_replaced():
    at = datetime(2025, 2, 4, 15, tzinfo=UTC)
    known = data({"AAPL": series(100, 100)}, verdicts={"AAPL": [verdict(at), verdict(at + timedelta(hours=100)),
                                                                verdict(at + timedelta(hours=110), bad=False)]})
    def active(hours, mode="verdicts"):
        return adverse_at(known, "AAPL", at + timedelta(hours=hours), mode) is not None
    assert [active(hours) for hours in (-0.01, 0, 72, 72.01, 100, 110, 111)] == [False, True, True, False, True, False, False]
    assert not active(0, "off") and not active(0, "sentiment") and adverse_at(known, "MSFT", at, "verdicts") is None


def test_net_negative_sentiment_needs_two_articles():
    at = datetime(2025, 2, 4, 15, tzinfo=UTC)
    def active(*sentiments, as_of=at + timedelta(hours=5)):
        rows = [(at + timedelta(hours=index), sentiment) for index, sentiment in enumerate(sentiments)]
        return adverse_at(data({"AAPL": series(100, 100)}, articles={"AAPL": rows}), "AAPL", as_of, "sentiment") is not None
    assert active("negative", "negative") and active("negative", "negative", "positive", "neutral")
    assert not active("negative") and not active("negative", "negative", "positive", "positive")
    assert not active("negative", "negative", as_of=at) and not active("negative", "negative", as_of=at + timedelta(hours=90))


def test_adverse_news_reaches_the_evaluator_only_after_it_was_known():
    late = session_bounds(START)[1] + timedelta(seconds=1)        # one second after the first close
    script = Script()
    result = replay(data({"AAPL": series(100, 100, 100)}, verdicts={"AAPL": [verdict(late)]}), FREE, evaluator=script)
    assert [set(call["adverse_news"]) for call in script.calls] == [set(), {"AAPL"}]
    assert result["counts"] == {"adverse_news_days": 1}


# ---- replies outside the contract

@pytest.mark.parametrize("reply, message", [
    ([], "must return an object"), (answer("sideways"), "macro_regime.label"), ({**answer(), "entries": None}, "entries"),
    ({**answer(), "open_stop_risk_pct": math.nan}, "open_stop_risk_pct"),
    (answer(entries=[entry("TSLA")]), "no bars"), (answer(entries=[entry(sleeve="value")]), "sleeve"),
    (answer(entries=[entry(quantity=1.5)]), "whole number"), (answer(entries=[entry(quantity=-1)]), "whole number"),
    (answer(entries=[entry(stop_distance=None)]), "stop_distance"), (answer(entries=[entry(stop_distance=0)]), "positive"),
    (answer(entries=[entry(exit_profile={"stop": 1})]), "exit profile"),
    (answer(exits=[{"symbol": "AAPL"}]), "not held"), (answer(defensive_allocation={"quantity": 1}), "defensive_allocation"),
])
def test_a_reply_outside_the_contract_stops_the_replay(reply, message):
    with pytest.raises(ReplayError, match=message):
        replay(data({"AAPL": series(100, 100, 100)}), FREE, evaluator=Script(reply))


def test_an_open_below_the_stop_distance_lapses():
    result = replay(data({"AAPL": series(100, 4, 4)}), FREE, evaluator=Script(answer(entries=[entry()])))
    assert result["counts"] == {"entries_without_room_for_a_stop": 1}


# ---- report

def test_undefined_metrics_are_none_and_the_report_is_valid_json():
    result = replay(data({"AAPL": series(100, 100, 100)}), evaluator=Script())
    metrics = result["metrics"]
    assert [metrics[key] for key in ("profit_factor", "expectancy_r", "win_rate_pct", "cost_drag_pct", "cagr_pct")] == [None] * 5
    assert (metrics["net_pnl"], metrics["max_drawdown_pct"], metrics["closed_trades"], metrics["turnover"]) == (0, 0, 0, 0)
    assert result["disclaimer"] == historical_replay.DISCLAIMER and "no guarantee" in result["disclaimer"]
    json.dumps(result, allow_nan=False)


def test_metrics_follow_the_trades_and_the_equity_curve():
    script = Script(answer(entries=[entry(), entry("MSFT")]), None,
                    answer(exits=[{"symbol": "AAPL", "reason": "momentum_rank_exit"}]))
    result = replay(data({"AAPL": series(100, 100, 110, 110, 110), "MSFT": series(100, 100, 100, (100, 100, 90, 92), 92)}),
                    FREE, evaluator=script)
    metrics = result["metrics"]
    win, loss = 1000 - sell_fee(100, 110), -500 - sell_fee(100, 95)
    assert metrics["profit_factor"] == pytest.approx(win / -loss)
    assert metrics["expectancy_r"] == pytest.approx((win / 500 + loss / 500) / 2)
    assert (metrics["win_rate_pct"], metrics["closed_trades"]) == (50, 2)
    assert metrics["net_pnl"] == pytest.approx(win + loss)
    equities = [point["equity"] for point in result["curve"]]
    assert metrics["max_drawdown_pct"] == pytest.approx((equities[2] - equities[3]) / equities[2] * 100)
    ratios = daily_ratio_metrics(equities, 100_000)
    assert (metrics["daily_sharpe"], metrics["daily_sortino"]) == (ratios["daily_sharpe"], ratios["daily_sortino"])
    assert result["sleeves"] == {"momentum": {"closed_trades": 2, "net_pnl": pytest.approx(win + loss)}}


def test_stop_risk_is_measured_against_equity_and_the_cap():
    script = Script(answer(entries=[entry()]), {**answer(), "open_stop_risk_pct": 0.06})
    metrics = replay(data({"AAPL": series(100, 100, 100, 100)}), FREE, evaluator=script)["metrics"]
    assert metrics["stop_risk_peak_pct"] == pytest.approx(0.5)
    assert (metrics["evaluator_stop_risk_peak_pct"], metrics["stop_risk_cap_pct"]) == (pytest.approx(6), pytest.approx(5))
    assert metrics["days_over_stop_risk_cap"] == 1


def test_regimes_are_reported_for_the_sessions_they_were_in_force():
    fund = {"symbol": "SGOV", "target_weight": 0.5, "quantity": 500, "entry_price": 100.0}
    script = Script(answer("risk_on", entries=[entry(stop_distance=50.0)]), answer("risk_off", defensive_allocation=fund))
    script.otherwise = answer("risk_off", defensive_allocation=fund)
    result = replay(data({"AAPL": series(100, 100, 90, 90), "SGOV": series(100, 100, 100, 100)}), FREE, evaluator=script)
    regimes = result["regimes"]
    assert [regimes[label]["sessions"] for label in ("risk_on", "cautious", "risk_off")] == [1, 0, 2]
    assert (regimes["risk_on"]["net_pnl"], regimes["risk_off"]["net_pnl"]) == (pytest.approx(0), pytest.approx(-1000))
    assert regimes["risk_off"]["return_pct"] == pytest.approx(-1)
    assert regimes["cautious"]["average_defensive_pct"] is None
    assert regimes["risk_off"]["average_defensive_pct"] == pytest.approx(50_000 / 99_000 * 100)


def test_higher_costs_lower_the_result_by_exactly_the_costs():
    def net(multiplier):
        script = Script(answer(entries=[entry(stop_distance=50.0)]))
        return replay(data({"AAPL": series(100, 100, 100)}), Scenario(cost_multiplier=multiplier), evaluator=script)["metrics"]
    once, twice = net(1), net(2)
    assert once["net_pnl"] < 0 and twice["net_pnl"] == pytest.approx(2 * once["net_pnl"])


@pytest.mark.parametrize("bad", [{"risk": "wild"}, {"news": "rumors"}, {"cost_mode": "free"}, {"starting_equity": 0},
                                 {"starting_equity": math.inf}, {"cost_multiplier": -1}])
def test_a_scenario_is_validated(bad):
    with pytest.raises(ValueError):
        Scenario(**bad)


# ---- loading from SQLite

def put_bars(path, symbol, rows, *, source="schwab", interval="1d"):
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executemany(
            "INSERT INTO history_bars(symbol, interval, ts_ms, source, open, high, low, close, volume, session, fetched_at_ms) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'regular', 1)",
            [(symbol, interval, int(news_store.moment(row["timestamp"]).timestamp() * 1000), source, row["open"], row["high"],
              row["low"], row["close"], row["volume"]) for row in rows])


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "replay.sqlite3"
    migrate_database(path)
    put_bars(path, "SPY", series(100, 101, 102, 103))
    put_bars(path, "QQQ", series(200, 201, 202, 203))
    return path


def test_only_cached_schwab_daily_bars_are_read(db):
    put_bars(db, "SPY", series(*[1] * 9), source="massive")
    put_bars(db, "AAPL", series(1, 1, 1), source="massive")
    put_bars(db, "SPY", series(5), interval="1h")
    loaded = load_data(db, ["spy", "QQQ", "SPY", "AAPL"], years=1)
    assert [item["close"] for item in loaded.bars["SPY"]] == [100, 101, 102, 103]
    assert (sorted(loaded.bars), loaded.missing, loaded.end) == (["QQQ", "SPY"], ("AAPL",), sessions(4)[-1])


def test_the_end_date_cuts_off_later_bars_and_warm_up_bars_stay(db):
    put_bars(db, "AAPL", series(50, 51, start=date(2024, 6, 3)))
    loaded = load_data(db, ["SPY", "AAPL"], years=0.01, end=sessions(3)[-1])
    assert [item["close"] for item in loaded.bars["SPY"]] == [100, 101, 102]
    assert loaded.missing == ("AAPL",)                            # it has old bars only
    put_bars(db, "SPY", series(90, start=date(2024, 6, 3)))
    assert load_data(db, ["SPY"], years=0.01).bars["SPY"][0]["close"] == 90


def test_archived_verdicts_and_sentiment_are_loaded_for_long_positions(db):
    at = datetime(2025, 2, 4, 15, tzinfo=UTC)
    for symbol, side in (("SPY", "long"), ("QQQ", "short")):
        news_store.save_verdict(db, symbol=symbol, as_of_utc=at, verdict="adverse", materiality=news_store.MATERIAL,
                                action=news_store.NO_ACTION, summary="Outlook cut.", context={"side": side})
    news_store.upsert_articles(db, [{"id": "a", "title": "Weak", "published_utc": "2025-02-04T14:00:00Z", "tickers": ["SPY"],
                                     "insights": [{"ticker": "SPY", "sentiment": "negative"}]}], fetched_at=at)
    loaded = load_data(db, ["SPY", "QQQ"], years=1)
    [(when, bad, facts)] = loaded.verdicts["SPY"]
    assert (when, bad, facts["summary"], "QQQ" in loaded.verdicts) == (at, True, "Outlook cut.", False)
    assert loaded.articles == {"SPY": [(at - timedelta(hours=1), "negative")]}


def test_loading_is_read_only_and_reports_missing_data(db, tmp_path):
    before = db.read_bytes()
    load_data(db, ["SPY"], years=1)
    assert db.read_bytes() == before
    with pytest.raises(ReplayError, match="No cached Schwab"):
        load_data(db, ["NVDA"])
    with pytest.raises(ReplayError, match="between"):
        load_data(db, ["SPY"], end=date(2020, 1, 2))
    with pytest.raises(sqlite3.OperationalError):
        load_data(tmp_path / "absent.sqlite3", ["SPY"])
    assert not (tmp_path / "absent.sqlite3").exists()
    with pytest.raises(ValueError):
        load_data(db, ["SPY"], years=0)


# ---- scenarios, presets and the command line

def buy_spy(*, bars_by_symbol, open_positions, **_):
    """An importable evaluator, so that worker processes can run it."""
    return answer(entries=[] if open_positions else [entry("SPY", quantity=100, stop_distance=20.0)])


def test_parallel_scenarios_equal_sequential_ones_in_order(db):
    loaded = load_data(db, ["SPY", "QQQ"], years=1)
    scenarios = [Scenario(name=str(multiplier), cost_multiplier=multiplier) for multiplier in (0, 1, 5)]
    parallel = run_scenarios(loaded, scenarios, workers=2, evaluator=buy_spy)
    assert parallel == run_scenarios(loaded, scenarios, evaluator=buy_spy)
    assert [result["scenario"]["name"] for result in parallel] == ["0", "1", "5"]
    assert parallel[0]["metrics"]["net_pnl"] > parallel[2]["metrics"]["net_pnl"]


def test_presets(monkeypatch):
    assert historical_replay.preset_symbols("spy_qqq") == tuple(universe.SPY_QQQ_SYMBOLS)
    assert historical_replay.preset_symbols("curated") == tuple(universe.CURATED_SYMBOLS)
    monkeypatch.setattr(universe, "MULTI_SLEEVE_SYMBOLS", ("SPY", "SGOV"), raising=False)
    assert historical_replay.preset_symbols("multi_sleeve") == ("SPY", "SGOV")
    with pytest.raises(ValueError):
        historical_replay.preset_symbols("everything")


@pytest.fixture
def allocator(monkeypatch):
    asked = []
    monkeypatch.setattr(historical_replay, "_default_evaluator",
                        lambda: (buy_spy, lambda risk, overrides: asked.append((risk, overrides))))
    return asked


def test_the_command_prints_a_report_or_json(db, allocator, capsys):
    arguments = ["--symbols-preset", "spy_qqq", "--db", str(db), "--years", "1"]
    assert behavioral_replay.main(arguments) == 0
    text = capsys.readouterr().out
    assert "Net P&L" in text and historical_replay.DISCLAIMER in text and "survivorship" in text
    assert behavioral_replay.main([*arguments, "--json", "--risk", "conservative", "aggressive"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert [result["scenario"]["risk"] for result in printed["results"]] == ["conservative", "aggressive"]
    assert (printed["status"], printed["disclaimer"]) == ("finished", historical_replay.DISCLAIMER)
    assert allocator == [("balanced", None), ("conservative", None), ("aggressive", None)]


def test_the_command_reports_what_it_cannot_do(tmp_path, capsys):
    assert behavioral_replay.main(["--mode", "guided", "--tier", "growth", "--db", str(tmp_path / "absent.sqlite3")]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "could not run" in captured.err
    assert behavioral_replay.main(["--symbols-preset", "spy_qqq", "--db", str(tmp_path / "absent.sqlite3")]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "could not run" in captured.err


def test_guided_replay_runs_and_refuses_missing_tier_funds(db, capsys):
    # Without VTI/VXUS/BND/SGOV bars, guided mode refuses honestly.
    assert behavioral_replay.main(["--mode", "guided", "--tier", "moderate", "--db", str(db), "--years", "1"]) == 1
    assert "could not run" in capsys.readouterr().err
    for sym, base in (("VTI", 250.0), ("VXUS", 60.0), ("BND", 75.0), ("SGOV", 100.0)):
        put_bars(db, sym, series(*[base + i * 0.2 for i in range(120)], start=date(2025, 1, 2)))
    assert behavioral_replay.main(["--mode", "guided", "--tier", "moderate", "--db", str(db), "--years", "1", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "guided" and out["status"] == "finished"
    result = out["results"][0]
    assert result["metrics"]["rebalances"] >= 1
    assert set(result["ending_holdings"]) == {"VTI", "VXUS", "BND", "SGOV"}
    assert result["ending_cash"] >= 0


def test_the_profile_used_here_is_a_real_exit_profile():
    assert exits.ExitProfile.from_dict(PROFILE).horizon == "swing"
