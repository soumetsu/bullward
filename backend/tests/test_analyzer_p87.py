"""Prompt 87 regression tests for the Trade Analyzer (R3 findings Z1-Z34). Each test reproduces one reviewed defect.

Five outcomes must stay apart: attractive, unattractive, needs confirmation, unsuitable for this portfolio, and
insufficient data. Missing or stale data never reads as AVOID and never allows DO.

Offline: every data source and the Tier 2 model are fakes (see test_analyzer.Fakes)."""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
from datetime import UTC, date, datetime, timedelta

import pytest

from backend import analyzer, history, risk, schwab
from backend.tests.test_analyzer import (EXPIRY, NOW, NOW_MS, Fakes, daily_bars, intraday_bars, model_reply,
                                         option_request, option_row, run, stock_quote, stock_request)

LEAPS = "2027-12-17"
PM_2030 = datetime(2026, 12, 17, 1, 30, tzinfo=UTC)          # 20:30 ET on Dec 16: regular session over


@pytest.fixture(autouse=True)
def _fresh_cache():
    analyzer.clear_cache()
    yield
    analyzer.clear_cache()


class BarFakes(Fakes):
    """Fakes whose daily and intraday bars can be replaced; ``None`` keeps the default."""

    def __init__(self, *, daily=None, primary=None, **kwargs):
        super().__init__(**kwargs)
        self.daily, self.primary = daily, primary

    async def bars(self, symbol, horizon, interval, *, start, end, db_path):
        chosen = self.daily if interval == "1d" else self.primary
        if chosen is None:
            return await super().bars(symbol, horizon, interval, start=start, end=end, db_path=db_path)
        self.calls["bars"] += 1
        return {"bars": chosen, "interval_minutes": {"1m": 1, "15m": 15, "1d": 390}[interval]}


def rising(count=1300, **over):
    return daily_bars(count=count, **over)


def falling(count=1300):
    return daily_bars(count=count, start=90.0, end=50.0)


def codes(result):
    return [f["code"] for f in result["gate"]["failures"]]


def only(body):
    return body["results"][0]


def coverage(result):
    return " | ".join(result["assessment"]["data"]["missing_coverage"])


def flaws(result):
    return " | ".join(f["text"] for f in result["flaws"])


def short(**over):
    return stock_request(side="short", targets=[{"kind": "stock", "symbol": "AAPL", "side": "short"}], **over)


def leaps_request(right="call", strike=50.0, **over):
    return option_request(targets=[{"kind": "option", "underlying": "AAPL", "expiry": LEAPS, "strike": strike,
                                    "right": right}], horizon="long_term", **over)


def leaps_chain(right="call", strike=50.0, **over):
    row = option_row(symbol=analyzer.option_code("AAPL", LEAPS, strike, right), expiry=LEAPS, strike=strike,
                     kind=right.upper(), bid=5.90, ask=6.00, theta=-0.0093, imp_vol=0.25)
    row.update(over)
    return {"spot": 50.01, "spot_time": NOW_MS - 500, "contracts": [row]}


# --------------------------------------------------------------------------- Z1: evidence follows the direction

def test_z1_long_only_scorecard_is_not_evidence_for_a_short():
    long_side, short_side = only(run(stock_request(), Fakes())), only(run(short(), Fakes()))
    assert long_side["verdict"] == "do"
    assert short_side["verdict"] == "wait"
    backtest = short_side["facts"]["backtest"]
    assert backtest["status"] == "not_applicable" and backtest["scorecard"] is None
    assert "long-only" in backtest["note"]
    assert short_side["assessment"]["category"] == "insufficient_data"


def test_z1_long_only_scorecard_is_not_evidence_for_a_put():
    put = option_row(symbol=analyzer.option_code("AAPL", EXPIRY, 50.0, "put"), kind="PUT", strike=50.0, delta=-0.45)
    fakes = BarFakes(chain={"spot": 50.01, "spot_time": NOW_MS - 500, "contracts": [put]},
                     daily=daily_bars(start=70.0, end=50.0))
    request = option_request(targets=[{"kind": "option", "underlying": "AAPL", "expiry": EXPIRY, "strike": 50.0,
                                       "right": "put"}])
    result = only(run(request, fakes))
    assert result["gate"]["passed"] is True and result["verdict"] != "do"
    assert result["facts"]["backtest"]["status"] == "not_applicable"


def test_z1_passing_evidence_says_the_current_signal_was_not_checked():
    assert "signal" in only(run(stock_request(), Fakes()))["facts"]["backtest"]["note"]


# --------------------------------------------------------------------------- Z2: missing data is never AVOID

@pytest.mark.parametrize("code", ["no_atr", "one_sided_quote", "crossed_quote", "missing_bid_size", "missing_ask_size",
                                  "spot_option_desync", "no_option_quote", "no_spot", "missing_volume",
                                  "missing_open_interest", "history_missing", "history_short", "stale_history"])
def test_z2_data_only_gate_failures_turn_every_model_verdict_into_wait(code):
    gate = {"passed": False, "failures": [analyzer._failure(code)]}
    for proposed in ("do", "avoid", "wait"):
        assert analyzer.enforce(proposed, gate, "ok", [])[0] == "wait"


def test_z2_structural_and_account_failures_keep_a_model_avoid():
    structural = {"passed": False, "failures": [analyzer._failure("no_atr"), analyzer._failure("volume_too_low")]}
    assert analyzer.enforce("avoid", structural, "ok", [])[0] == "avoid"
    sizing = {"passed": False, "failures": [analyzer._failure("size_zero")]}
    assert analyzer.enforce("avoid", sizing, "ok", [])[0] == "avoid"
    assert analyzer.enforce("do", sizing, "ok", [])[0] == "wait"


def test_z2_missing_primary_bars_read_as_insufficient_data():
    result = only(run(stock_request(horizon="intraday"),
                      BarFakes(primary=[], ask=model_reply(("avoid", 0.8)), model_configured=True)))
    assert result["verdict"] == "wait" and result["assessment"]["category"] == "insufficient_data"
    assert result["assessment"]["market"]["verdict"] == "wait"
    assert result["assessment"]["market"]["data_only"] is True


# --------------------------------------------------------------------------- Z3, Z4: long-term history

@pytest.mark.parametrize("proposed", ["do", "avoid", "wait", None])
def test_z3_long_term_without_history_is_always_insufficient_data(proposed):
    fakes = BarFakes(daily=[]) if proposed is None else BarFakes(
        daily=[], ask=model_reply((proposed, 0.8)), model_configured=True)
    result = only(run(stock_request(horizon="long_term"), fakes))
    assert result["verdict"] == "wait" and result["assessment"]["category"] == "insufficient_data"
    assert "history_missing" in codes(result) and "no_atr" not in codes(result)


@pytest.mark.parametrize("count", [40, 275, 600])
def test_z4_short_long_term_history_is_insufficient_data_not_a_setup(count):
    fakes = BarFakes(daily=rising(count), ask=model_reply(("do", 0.9)), model_configured=True)
    result = only(run(stock_request(horizon="long_term"), fakes))
    assert result["verdict"] == "wait" and "history_short" in codes(result)
    assert result["assessment"]["category"] == "insufficient_data"
    assert result["assessment"]["data"]["status"] == "missing_history"
    assert "years of daily history" in coverage(result)
    assert fakes.calls["ask"] == 0 and "None" not in result["reasoning_summary"]


def _cache_daily(db, bars, *, covered=False):
    rows = [{"symbol": "AAPL", "interval": "1d",
             "ts_ms": int(datetime.fromisoformat(b["timestamp"].replace("Z", "+00:00")).timestamp() * 1000)
             - 9 * 3_600_000 - 1_800_000, "source": "schwab", "open": b["open"], "high": b["high"], "low": b["low"],
             "close": b["close"], "volume": b["volume"], "vwap": None, "trades": None, "session": "regular",
             "adjusted": True} for b in bars]
    history.upsert_bars(db, rows)
    if covered:
        history.store_fetch(db, "AAPL", "1d", "schwab", [], (NOW_MS - 3000 * 86_400_000, NOW_MS), NOW_MS)


class DailySchwab:
    def __init__(self, bars):
        self.bars, self.requests = bars, []

    def state(self):
        return "ok"

    async def price_history(self, symbol, *, start_ms, end_ms, **kwargs):
        self.requests.append((start_ms, end_ms))
        out = []
        for b in self.bars:
            ts = int(datetime.fromisoformat(b["timestamp"].replace("Z", "+00:00")).timestamp() * 1000)
            out.append({"datetime": ts, "open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"],
                        "volume": b["volume"]})
        return out


def _load_daily(db, *, days=analyzer.LONG_TERM_LOOKBACK_DAYS, schwab_state="ok"):
    return asyncio.run(analyzer._default_bars("AAPL", "swing", "1d", start=NOW - timedelta(days=days), end=NOW,
                                              db_path=db, now=NOW, schwab_state=schwab_state))


def test_z4_a_shallow_daily_cache_is_deepened_for_long_term(temp_db, monkeypatch):
    _cache_daily(temp_db, rising(275))
    client = DailySchwab(rising(1300))
    monkeypatch.setattr(schwab, "get_client", lambda: client)
    monkeypatch.setattr(history, "now_ms", lambda: NOW_MS)
    loaded = _load_daily(temp_db)
    assert client.requests, "the short cache must trigger a provider request"
    assert min(start for start, _ in client.requests) <= NOW_MS - 1890 * 86_400_000
    assert len(loaded["bars"]) > 1200 and loaded["history_meta"]["recovered"] is True


def test_z4_a_provider_that_was_already_asked_is_not_asked_again(temp_db, monkeypatch):
    _cache_daily(temp_db, rising(275), covered=True)
    client = DailySchwab(rising(1300))
    monkeypatch.setattr(schwab, "get_client", lambda: client)
    monkeypatch.setattr(history, "now_ms", lambda: NOW_MS)
    loaded = _load_daily(temp_db)
    assert client.requests == [] and 250 < len(loaded["bars"]) <= 275      # the loader drops market holidays


def test_z4_a_short_cache_without_schwab_is_reported_as_partial(temp_db):
    _cache_daily(temp_db, rising(275))
    meta = _load_daily(temp_db, schwab_state="needs_login")["history_meta"]
    assert meta["status"] == "partial" and "2025" in meta["detail"] and meta["stale"] is False


# --------------------------------------------------------------------------- Z5: stale bars

JUNE = date(2026, 6, 30)


@pytest.mark.parametrize("horizon", ["swing", "long_term"])
def test_z5_stale_daily_bars_hold_the_verdict(horizon):
    fakes = BarFakes(daily=rising(last_day=JUNE), ask=model_reply(("do", 0.9)), model_configured=True)
    result = only(run(stock_request(horizon=horizon), fakes))
    assert result["verdict"] == "wait" and "stale_history" in codes(result)
    assert result["assessment"]["category"] == "insufficient_data"
    assert result["assessment"]["data"]["status"] == "stale_history"
    assert fakes.calls["ask"] == 0


def test_z5_stale_daily_bars_are_reported_on_intraday_and_their_levels_dropped():
    result = only(run(stock_request(horizon="intraday"), BarFakes(daily=rising(last_day=JUNE))))
    assert result["verdict"] == "wait" and "2026-06-30" in coverage(result)
    assert result["assessment"]["data"]["status"] == "stale_history"
    assert result["facts"]["levels"]["prior_high"] is None and result["facts"]["levels"]["session_high"] is not None
    assert result["facts"]["trend"]["higher_timeframe"] == "unknown"
    assert result["facts"]["price"]["avg_daily_volume"] is None


def test_z5_missing_daily_bars_on_intraday_block_do():
    result = only(run(stock_request(horizon="intraday"),
                      BarFakes(daily=[], ask=model_reply(("do", 0.9)), model_configured=True)))
    assert result["verdict"] == "wait" and "history_missing" in codes(result)


# --------------------------------------------------------------------------- Z6, Z20: long-term options

@pytest.mark.parametrize("right, bars, verdict", [
    ("call", rising(), "do"), ("call", falling(), "wait"), ("put", falling(), "do"), ("put", rising(), "wait")])
def test_z6_long_term_option_verdict_follows_the_trend_direction(right, bars, verdict):
    fakes = BarFakes(daily=bars, chain=leaps_chain(right, delta=0.55 if right == "call" else -0.45),
                     account={"id": "live", "equity": 1_000_000.0, "cash": 1_000_000.0, "option_power": 1_000_000.0,
                              "risk_level": "balanced", "positions": []})
    fakes_bars = fakes.bars

    async def bars_with_flat_benchmark(symbol, horizon, interval, *, start, end, db_path):
        if symbol == "SPY":
            return {"bars": daily_bars(count=1300, start=50.0, end=50.0), "interval_minutes": 390}
        return await fakes_bars(symbol, horizon, interval, start=start, end=end, db_path=db_path)
    fakes.bars = bars_with_flat_benchmark
    result = only(run(leaps_request(right), fakes))
    assert result["gate"]["passed"] is True, codes(result)
    assert result["verdict"] == verdict, flaws(result)


def test_z20_leaps_ignore_same_day_volume_but_keep_open_interest_and_spread():
    def gate(**over):
        return codes(only(run(leaps_request(), BarFakes(daily=rising(), chain=leaps_chain(**over)))))
    assert not any(c in gate(volume=22) + gate(volume=None) for c in ("volume_too_low", "missing_volume"))
    assert "open_interest_too_low" in gate(open_interest=40)
    assert "spread_pct_too_wide" in gate(bid=4.00, ask=6.00)
    near = option_row(volume=22)
    assert "volume_too_low" in codes(only(run(option_request(), Fakes(
        chain={"spot": 50.01, "spot_time": NOW_MS - 500, "contracts": [near]}))))


def test_z20_leaps_get_a_long_dated_premium_plan():
    result = only(run(leaps_request(), BarFakes(daily=rising(), chain=leaps_chain())))
    profile = result["risk"]["exit_profile"]
    assert profile["leaps"] is True and profile["roll_dte"] == analyzer.LEAPS_ROLL_DTE
    assert result["risk"]["stop"] == pytest.approx(3.00) and result["risk"]["target"] == pytest.approx(12.00)
    stock_only = only(run(leaps_request(mode="stock_only"), BarFakes(daily=rising(), chain=leaps_chain())))
    assert stock_only["plan"]["stop"] == pytest.approx(3.00)
    assert stock_only["plan"]["target"] == pytest.approx(12.00)


# --------------------------------------------------------------------------- Z7: off-hours and old quotes

def _off_hours_quote(**over):
    stamp = int(PM_2030.timestamp() * 1000) - 500
    return stock_quote(bid=49.75, ask=50.25, quote_time_ms=stamp, time=stamp, recv_ts_ms=stamp + 100, **over)


@pytest.mark.parametrize("horizon", ["intraday", "swing"])
@pytest.mark.parametrize("proposed", [None, "avoid"])
def test_z7_an_off_hours_spread_needs_confirmation(horizon, proposed):
    model = {} if proposed is None else {"ask": model_reply((proposed, 0.8)), "model_configured": True}
    evening = intraday_bars(15, until=PM_2030)
    for bar in evening:
        bar["high"] = 51.0
    fakes = BarFakes(quote=_off_hours_quote(), now=PM_2030, primary=evening,
                     daily=daily_bars(last_day=date(2026, 12, 16)), **model)
    result = only(run(stock_request(horizon=horizon), fakes))
    assert result["verdict"] == "wait" and result["assessment"]["category"] == "market_closed"
    assert "spread_unconfirmed" in codes(result) and "spread_pct_too_wide" not in codes(result)


def test_z7_the_same_spread_in_regular_hours_is_still_avoid():
    result = only(run(stock_request(horizon="swing"), Fakes(quote=stock_quote(bid=49.75, ask=50.25))))
    assert result["verdict"] == "avoid" and "spread_pct_too_wide" in codes(result)


def test_z7_an_old_quote_in_regular_hours_is_insufficient_data():
    old = NOW_MS - 600_000
    result = only(run(stock_request(horizon="swing"),
                      Fakes(quote=stock_quote(bid=49.75, ask=50.25, quote_time_ms=old, time=old, recv_ts_ms=old))))
    assert result["verdict"] == "wait" and result["assessment"]["category"] == "insufficient_data"
    assert result["assessment"]["next_action"]["retry_helps"] is True


def test_z7_long_term_off_hours_spread_is_only_a_note():
    fakes = BarFakes(quote={**_off_hours_quote(), "bid": 49.0, "ask": 51.0}, now=PM_2030, daily=rising(last_day=date(2026, 12, 16)))
    result = only(run(stock_request(horizon="long_term"), fakes))
    assert [f["severity"] for f in result["flaws"] if "spread" in f["text"]] == ["low"]
    assert result["verdict"] == "do"


# --------------------------------------------------------------------------- Z9, Z10, Z26, Z27: portfolio

def account(**over):
    base = {"id": "live", "equity": 100_000.0, "cash": 100_000.0, "option_power": 100_000.0,
            "risk_level": "balanced", "positions": []}
    return {**base, **over}


HELD = {"symbol": "AAPL", "shares": 1000, "instrument": "EQUITY", "value": 50_000.0}


def test_z9_existing_holdings_count_against_the_position_cap():
    fakes = Fakes(account=account(risk_level="conservative", positions=[HELD]), ask=model_reply(("do", 0.8)),
                  model_configured=True)
    result = only(run(stock_request(), fakes))
    portfolio = result["assessment"]["portfolio"]
    assert result["verdict"] == "wait" and result["risk"]["quantity"] == 0
    assert portfolio["status"] == "concentrated" and result["assessment"]["category"] == "portfolio_constraint"
    assert portfolio["holding"] == {"direction": "up", "shares": 1000, "contracts": 0, "value": 50_000.0,
                                    "pct_of_equity": 50.0, "max_pct": 15.0}
    assert "50% of equity" in portfolio["summary"]
    assert result["assessment"]["market"]["verdict"] == "do"
    assert fakes.payloads[0]["targets"][0]["holding"]["pct_of_equity"] == 50.0


@pytest.mark.parametrize("level, cap", [("conservative", 0.15), ("balanced", 0.20), ("aggressive", 0.20)])
def test_z9_size_respects_the_risk_level_position_cap(level, cap):
    r = only(run(stock_request(), Fakes(account=account(risk_level=level))))["risk"]
    assert r["quantity"] * r["entry"] <= cap * 100_000


def test_z9_a_tighter_portfolio_cap_is_used_and_a_partial_holding_leaves_the_rest():
    r = only(run(stock_request(), Fakes(account=account(max_position_pct=0.05))))["risk"]
    assert r["quantity"] == math.floor(5_000 / 50.02)
    held = {**HELD, "shares": 300, "value": 15_000.0}
    result = only(run(stock_request(), Fakes(account=account(positions=[held]))))
    assert result["risk"]["quantity"] == math.floor(5_000 / 50.02)
    assert result["assessment"]["portfolio"]["status"] == "fits"
    assert "300 shares" in result["assessment"]["portfolio"]["summary"]


def test_z9_default_account_returns_position_values_and_the_effective_cap(temp_db):
    with sqlite3.connect(temp_db) as connection:
        connection.execute("INSERT OR REPLACE INTO paper_risk VALUES ('live','conservative')")
    loaded = analyzer._default_account(temp_db, "live")
    assert loaded["max_position_pct"] == 0.15 and loaded["max_positions"] == 3
    assert loaded["small_portfolio_override"] is False
    assert all("value" in p for p in loaded["positions"])


def test_z10_option_max_loss_is_the_whole_premium_and_the_stop_loss_is_separate():
    r = only(run(option_request(), Fakes()))["risk"]
    assert r["max_loss"] == pytest.approx(r["quantity"] * 105.0) and r["quantity"] == 25
    assert r["loss_at_stop"] == pytest.approx(981.25)
    stock = only(run(stock_request(), Fakes()))["risk"]
    assert stock["max_loss"] is None and stock["loss_at_stop"] == pytest.approx(2.01 * stock["quantity"])


def test_z26_a_failed_portfolio_read_is_not_a_sizing_problem():
    result = only(run(stock_request(), Fakes(account=None)))
    a = result["assessment"]
    assert a["category"] == "portfolio_unavailable" and a["portfolio"]["status"] == "unavailable"
    assert "could not be read" in a["primary_reason"] and a["next_action"]["retry_helps"] is True


def test_z26_a_market_wait_stays_the_primary_reason_when_sizing_also_fails():
    result = only(run(stock_request(), Fakes(account=account(equity=100.0, cash=5.0), evidence="failed")))
    a = result["assessment"]
    assert a["market"]["verdict"] == "wait" and a["category"] != "portfolio_constraint"
    assert "no stored strategy" in a["primary_reason"].lower() and "size" in a["primary_reason"].lower()


def test_z27_the_small_portfolio_override_is_shown_as_information_only():
    small = account(equity=4_000.0, cash=4_000.0, option_power=4_000.0)
    fakes = Fakes(account=small, chain={"spot": 50.01, "spot_time": NOW_MS - 500,
                                        "contracts": [option_row(bid=2.95, ask=3.00)]})
    result = only(run(option_request(), fakes))
    assert result["risk"]["quantity"] == 0 and result["verdict"] == "wait"
    info = result["risk"]["small_portfolio_override"]
    assert info["quantity"] == 1 and info["enabled"] is False
    assert info["premium"] == pytest.approx(300.0) and info["premium_pct"] == pytest.approx(7.5)
    assert info["loss_at_stop"] == pytest.approx(107.5) and info["stop_risk_pct"] == pytest.approx(2.69)
    assert only(run(option_request(), Fakes()))["risk"]["small_portfolio_override"] is None


# --------------------------------------------------------------------------- Z11, Z13: catalysts

def earnings(days):
    start = NOW + timedelta(days=days)
    return {"kind": "earnings", "symbol": "AAPL", "start": start, "end": start + timedelta(hours=1), "label": "Q1"}


def test_z11_known_earnings_are_shown_to_the_user_and_the_model():
    fakes = Fakes(calendar=[earnings(1)], ask=model_reply(("do", 0.8)), model_configured=True)
    result = only(run(stock_request(horizon="swing"), fakes))
    fact = result["facts"]["earnings"]
    assert fact["date"] == "2026-12-17" and fact["days_away"] == 1 and fact["inside_hold"] is True
    assert "Earnings are scheduled for 2026-12-17" in flaws(result)
    assert fakes.payloads[0]["targets"][0]["facts"]["earnings"]["inside_hold"] is True


def test_z11_earnings_after_the_hold_are_a_fact_not_a_flaw():
    result = only(run(stock_request(horizon="swing", hold_days=3), Fakes(calendar=[earnings(10)])))
    assert result["facts"]["earnings"]["inside_hold"] is False and "Earnings are scheduled" not in flaws(result)


def test_z11_a_missing_calendar_is_disclosed(monkeypatch):
    monkeypatch.delenv("INVEST_EVENT_CALENDAR", raising=False)
    result = only(run(stock_request(), Fakes()))
    assert result["facts"]["earnings"]["status"] == "not_configured"
    assert "earnings calendar" in coverage(result)
    assert result["assessment"]["data"]["status"] == "ok"      # a disclosure, not a data fault


@pytest.mark.parametrize("status", ["unconfigured", "unavailable", "judge_error"])
def test_z13_a_news_outage_is_missing_coverage_not_a_flaw(status):
    news = {"status": status, "used": False, "material": None, "category": None, "horizon": None, "reason": "x",
            "summary": "", "count": 0}
    result = only(run(stock_request(reasons=["earnings"]), Fakes(news=news)))
    assert "cite earnings" not in flaws(result) and "News" in coverage(result)
    assert result["verdict"] == "do"
    checked = only(run(stock_request(reasons=["earnings"]), Fakes()))
    assert "cite earnings" in flaws(checked) and checked["verdict"] == "wait"


# --------------------------------------------------------------------------- Z12: unavailable activity

@pytest.mark.parametrize("field, code, label", [
    ("volume", "missing_volume", "Volume unavailable"),
    ("open_interest", "missing_open_interest", "Open interest unavailable")])
def test_z12_unavailable_activity_is_insufficient_data(field, code, label):
    fakes = Fakes(chain={"spot": 50.01, "spot_time": NOW_MS - 500, "contracts": [option_row(**{field: None})]})
    result = only(run(option_request(), fakes))
    failure = next(f for f in result["gate"]["failures"] if f["code"] == code)
    assert failure["label"] == label and result["verdict"] == "wait"
    assert result["assessment"]["category"] == "insufficient_data"


# --------------------------------------------------------------------------- Z14: no paid call for a forced verdict

def _old_quote():
    old = NOW_MS - 120_000
    return stock_quote(quote_time_ms=old, time=old, recv_ts_ms=old + 100)


@pytest.mark.parametrize("fakes, request_body", [
    (dict(quote=_old_quote()), stock_request()),
    (dict(quote=stock_quote(delayed=True)), stock_request()),
    (dict(quotes={}), stock_request()),
    (dict(daily=[]), stock_request(horizon="long_term")),
    (dict(daily=[]), stock_request(horizon="long_term", refresh_history=True))])
def test_z14_no_model_call_when_the_verdict_is_forced(fakes, request_body):
    fake = BarFakes(ask=model_reply(("do", 0.9)), model_configured=True, **fakes)
    result = only(run(request_body, fake))
    assert fake.calls["ask"] == 0 and result["verdict"] == "wait"
    assert result["ai"] == {"used": False, "model": None, "overridden_by_gate": False, "error": "skipped_missing_data"}


def test_z14_only_open_targets_are_sent_and_replies_map_back_to_them():
    request = stock_request(targets=[{"kind": "stock", "symbol": "ZZZZ", "side": "long"},
                                     {"kind": "stock", "symbol": "AAPL", "side": "long"}])
    fakes = Fakes(ask=model_reply(("do", 0.8)), model_configured=True)
    first, second = run(request, fakes)["results"]
    assert [t["label"] for t in fakes.payloads[0]["targets"]] == ["AAPL"]
    assert first["verdict"] == "wait" and first["ai"]["error"] == "skipped_missing_data"
    assert second["verdict"] == "do" and second["ai"]["used"] is True and second["confidence"] == 0.8


@pytest.mark.parametrize("horizon", ["swing", "long_term"])
def test_z14_relaxed_horizons_reuse_a_result_for_a_few_minutes(horizon):
    old = NOW_MS - 60_000
    fakes = BarFakes(daily=rising(), quote=stock_quote(quote_time_ms=old, time=old, recv_ts_ms=old),
                     ask=model_reply(("wait", 0.5)), model_configured=True)
    request = stock_request(horizon=horizon)
    assert run(request, fakes, use_cache=True)["cached"] is False
    fakes.now = NOW + timedelta(seconds=90)
    again = run(request, fakes, use_cache=True)
    assert again["cached"] is True and again["age_ms"] == 90_000 and fakes.calls["ask"] == 1
    fakes.now = NOW + timedelta(seconds=analyzer.RELAXED_CACHE_SECONDS + 1)
    assert run(request, fakes, use_cache=True)["cached"] is False and fakes.calls["ask"] == 2


# --------------------------------------------------------------------------- Z16, Z17: confidence and model text

def test_z16_confidence_carries_its_basis_and_is_hidden_for_data_gaps():
    rule = only(run(stock_request(), Fakes()))
    assert rule["confidence_basis"] == "rule" and rule["confidence"] is not None
    model = only(run(stock_request(), Fakes(ask=model_reply(("do", 0.8)), model_configured=True)))
    assert model["confidence_basis"] == "model" and model["confidence"] == 0.8
    gap = only(run(stock_request(), Fakes(quote=_old_quote())))
    assert gap["confidence"] is None and gap["confidence_basis"] is None


def _model_item(**over):
    item = {"verdict": "do", "confidence": 0.9, "headline": "Trend intact", "flaws": [], "would_change_if": [],
            "reasoning_summary": "The trend is intact."}
    return {**item, **over}


def test_z17_a_model_do_with_its_own_high_flaw_is_held():
    reply = model_reply(_model_item(flaws=[{"severity": "high", "text": "Company filed for bankruptcy."}]))
    result = only(run(stock_request(), Fakes(ask=reply, model_configured=True)))
    assert result["verdict"] == "wait" and result["ai"]["overridden_by_gate"] is True


def test_z17_invented_numbers_are_not_displayed():
    reply = model_reply(_model_item(
        headline="Buy: target 999", would_change_if=["Price breaks 1234.56", "Price closes above 51"],
        flaws=[{"severity": "medium", "text": "RSI is 91.7."}],
        reasoning_summary="ATR is 2. The fair value is $812.40. The 200-day trend is up."))
    result = only(run(stock_request(), Fakes(ask=reply, model_configured=True)))
    text = json.dumps([result["headline"], result["would_change_if"], result["reasoning_summary"],
                       result["assessment"]["primary_reason"]])
    for invented in ("999", "1234.56", "812.4"):
        assert invented not in text
    assert "Price closes above 51" in result["would_change_if"] and "ATR is 2." in result["reasoning_summary"]
    assert any("91.7" in f["text"] and "not in the supplied data" in f["text"] for f in result["flaws"])


def test_z17_instructions_forbid_new_numbers():
    assert "never calculate" in analyzer.INSTRUCTIONS.lower()


# --------------------------------------------------------------------------- Z18, Z19: option facts and economics

def test_z18_iv_percentile_needs_a_real_time_span():
    def option(**over):
        fakes = Fakes(chain={"spot": 50.01, "spot_time": NOW_MS - 500, "contracts": [option_row(**over)]})
        return only(run(option_request(), fakes))["facts"]["option"]
    short_span = option(history_span_days=0.4)
    assert short_span["iv_percentile"] is None and short_span["iv_recent_rank"] == 60.0
    assert short_span["iv_samples"] == 5 and short_span["iv_history_days"] == 0.4
    assert option()["iv_percentile"] is None
    assert option(history_span_days=40)["iv_percentile"] == 60.0


def test_z18_default_chain_measures_the_sample_span(temp_db, monkeypatch):
    from backend import option_chain
    code = analyzer.option_code("AAPL", EXPIRY, 51.0, "call")
    with sqlite3.connect(temp_db) as connection:
        connection.executemany("INSERT INTO option_iv VALUES (?,?,?)",
                               [(code, NOW_MS - 2 * 86_400_000, 0.3), (code, NOW_MS, 0.4)])

    async def chain_async(*_args, **_kwargs):
        return {"spot": 50.0, "contracts": [{"symbol": code}, {"symbol": "OTHER"}]}
    monkeypatch.setattr(option_chain, "chain_async", chain_async)
    chain = asyncio.run(analyzer._default_chain(temp_db, "AAPL", EXPIRY, 51.0))
    assert chain["contracts"][0]["history_span_days"] == pytest.approx(2.0)
    assert chain["contracts"][1].get("history_span_days") is None


def _option_result(request=None, **over):
    fakes = Fakes(chain={"spot": 50.01, "spot_time": NOW_MS - 500, "contracts": [option_row(**over)]})
    return only(run(request or option_request(), fakes))


def test_z19_break_even_beyond_the_expected_move_holds_the_verdict():
    result = _option_result(bid=4.00, ask=4.05, delta=0.5)      # break-even 55.05 against a 2.22 expected move
    assert result["verdict"] == "wait" and "break-even" in flaws(result).lower()


def test_z19_high_iv_and_theta_over_the_hold_are_flaws():
    assert "implied volatility" in flaws(_option_result(history_span_days=40, imp_vol=0.41)).lower()
    decay = _option_result(option_request(horizon="swing", hold_days=7), theta=-0.09)
    assert "time decay" in flaws(decay).lower() and decay["verdict"] == "wait"


def test_z19_expected_move_is_also_given_for_the_planned_hold():
    option = _option_result(option_request(horizon="swing", hold_days=2))["facts"]["option"]
    assert option["expected_move_hold"] == pytest.approx(50.01 * 0.30 * math.sqrt(2 / 365), abs=0.01)
    assert option["hold_days_used"] == 2


# --------------------------------------------------------------------------- Z21: long-term stop and selectivity

def _choppy(daily_pct, count=1300, last=50.0):
    """A flat-to-rising series whose closes alternate by ``daily_pct`` so its volatility is known."""
    bars = daily_bars(count=count, start=last * 0.6, end=last)
    for i, b in enumerate(bars):
        b["close"] *= 1 + (daily_pct if i % 2 else 0)
        b["high"], b["low"] = b["close"] * 1.01, b["close"] * 0.99
    return bars


def test_z21_the_long_term_stop_scales_with_volatility_between_a_floor_and_a_ceiling():
    def pct(volatility, hold=None):
        return analyzer.long_term_stop_pct(volatility, hold)
    assert pct(5.0) == analyzer.LONG_TERM_STOP_FLOOR
    assert pct(90.0) == analyzer.LONG_TERM_STOP_CEILING
    assert pct(28.0) == pytest.approx(0.28 * analyzer.LONG_TERM_STOP_VOL)
    assert pct(32.0, 180) < pct(32.0, 365) < pct(32.0, 500)
    assert pct(None) == analyzer.LONG_TERM_STOP_CEILING


def test_z21_a_volatile_stock_gets_a_wider_stop_and_a_smaller_position():
    calm = only(run(stock_request(horizon="long_term"), BarFakes(daily=rising())))["risk"]
    wild = only(run(stock_request(horizon="long_term"), BarFakes(daily=_choppy(0.02))))["risk"]
    assert wild["exit_profile"]["stop_pct"] > calm["exit_profile"]["stop_pct"] == 20.0
    assert wild["stop"] < calm["stop"] and wild["quantity"] < calm["quantity"]
    assert "volatility" in wild["note"]


def _long_term_verdict(**lt):
    facts = {"long_term": {"trend": "up", "history_years": 5.2, "vs_sma200_pct": 5.0, "relative_1y_pct": 4.0,
                           "return_1y_pct": 12.0, **lt}, "news": {"material": None}}
    target = {"kind": "stock", "symbol": "AAPL", "side": "long"}
    return analyzer.deterministic_verdict(target, {"passed": True, "failures": []}, facts, [], "ok", "long_term")


@pytest.mark.parametrize("change", [
    {"trend": "mixed"}, {"trend": "unknown"}, {"trend": "down"}, {"vs_sma200_pct": 40.0}, {"relative_1y_pct": -25.0},
    {"relative_1y_pct": None}, {"return_1y_pct": -3.0}])
def test_z21_long_term_do_needs_more_than_price_above_the_average(change):
    assert _long_term_verdict()[0] == "do"
    assert _long_term_verdict(**change)[0] == "wait"


def test_z21_unreviewed_material_news_holds_a_rule_based_long_term_do():
    news = {"status": "judged", "used": True, "material": True, "category": "legal", "horizon": "long_term",
            "reason": "Legal: probe", "summary": "- probe", "count": 1}
    result = only(run(stock_request(horizon="long_term"), BarFakes(daily=rising(), news=news)))
    assert result["verdict"] == "wait" and "news" in result["headline"].lower()


def test_z21_long_term_discloses_that_it_is_price_based():
    result = only(run(stock_request(horizon="long_term"), BarFakes(daily=rising())))
    assert result["verdict"] == "do" and "valuation" in coverage(result).lower()


# --------------------------------------------------------------------------- Z24, Z25: conditions and spread copy

def test_z24_level_conditions_are_one_sided_and_never_already_true():
    above = only(run(stock_request(),
                     Fakes(quote=stock_quote(last=52.0, price=52.0, bid=51.99, ask=52.01), evidence="failed")))
    assert not any("prior day high" in line for line in above["would_change_if"])
    below = only(run(stock_request(), Fakes(evidence="failed")))
    line = next(line for line in below["would_change_if"] if "prior day high" in line)
    assert "below the" not in line and "51" in line
    down = only(run(short(), Fakes(evidence="failed")))
    assert any("below the prior day low 49" in line for line in down["would_change_if"])


def test_z24_a_flaw_that_caused_the_wait_gets_its_own_condition():
    result = only(run(stock_request(), Fakes(quote=stock_quote(last=56.0, price=56.0, bid=55.99, ask=56.01))))
    assert "chases an extended move" in flaws(result) and result["verdict"] == "wait"
    assert any("20-bar average" in line and "50" in line for line in result["would_change_if"])


@pytest.mark.parametrize("code", ["one_sided_quote", "crossed_quote", "bid_size_too_small", "ask_size_too_small",
                                  "price_too_low", "avg_volume_too_low", "spot_option_desync", "expired_contract"])
def test_z24_every_gate_failure_names_a_condition(code):
    gate = {"passed": False, "failures": [analyzer._failure(code)]}
    assert analyzer.would_change_if_rules(gate, {"backtest": {"status": "passed"}}, "intraday")


@pytest.mark.parametrize("horizon, spread, passes", [
    ("scalp", 0.24, True), ("scalp", 0.36, False), ("intraday", 0.54, True), ("intraday", 0.72, False),
    ("swing", 1.38, True), ("swing", 1.62, False)])
def test_z25_stock_spread_gate_scales_with_price(horizon, spread, passes):
    quote = stock_quote(last=600.0, price=600.0, bid=600 - spread / 2, ask=600 + spread / 2)
    failures = [f["code"] for f in analyzer.stock_gate(quote, now=NOW, avg_volume=2_000_000, horizon=horizon)]
    assert ("spread_pct_too_wide" not in failures) is passes and "spread_abs_too_wide" not in failures


def test_z25_a_wide_spread_names_its_cap_and_does_not_claim_it_can_never_clear():
    result = only(run(stock_request(horizon="intraday"), Fakes(quote=stock_quote(bid=49.75, ask=50.25))))
    assert any("0.10%" in line for line in result["would_change_if"])
    assert "will not clear" not in result["assessment"]["next_action"]["retry_note"]


# --------------------------------------------------------------------------- Z29 - Z32

def test_z29_an_unlisted_contract_is_not_a_quote_problem():
    fakes = Fakes(chain={"spot": 50.01, "spot_time": NOW_MS - 500, "expiry": EXPIRY, "contracts": [
        option_row(symbol=analyzer.option_code("AAPL", EXPIRY, 55.0, "call"), strike=55.0)]})
    result = only(run(option_request(), fakes))
    assert codes(result) == ["contract_not_listed"] and result["verdict"] == "wait"
    assert "not listed" in result["assessment"]["primary_reason"] and "55" in result["assessment"]["primary_reason"]
    assert result["assessment"]["next_action"]["retry_helps"] is False


def test_z30_stale_evidence_does_not_count_as_passed():
    fakes = Fakes()
    fresh = fakes.evidence
    fakes.evidence = lambda *args: {**fresh(*args), "stale": True}
    result = only(run(stock_request(), fakes))
    assert result["facts"]["backtest"]["status"] == "stale" and result["verdict"] == "wait"
    assert "older than 7 days" in result["headline"]


@pytest.mark.parametrize("horizon", ["scalp", "intraday"])
def test_z31_a_multi_day_hold_contradicts_a_same_day_horizon(horizon):
    result = only(run(stock_request(horizon=horizon, hold_days=90), Fakes()))
    assert result["verdict"] == "wait" and "90 days" in flaws(result)
    assert "same-day" in flaws(result)
    assert only(run(stock_request(horizon=horizon, hold_days=1), Fakes()))["verdict"] == "do"


def test_z32_the_overnight_note_only_appears_when_the_kill_switch_is_on(monkeypatch):
    target = {"kind": "stock", "symbol": "AAPL", "side": "long"}
    allowed = " ".join(analyzer.risk_notes(target, "swing", NOW, overnight=True))
    blocked = " ".join(analyzer.risk_notes(target, "swing", NOW, overnight=False))
    assert "INVEST_ALLOW_OVERNIGHT=1" not in allowed + blocked
    assert "switched off" in blocked and "switched off" not in allowed
    monkeypatch.delenv("INVEST_ALLOW_OVERNIGHT", raising=False)
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    assert analyzer._default_overnight() is True
    monkeypatch.setenv("INVEST_DISABLE_OVERNIGHT", "1")
    assert analyzer._default_overnight() is False


def test_z34_reward_to_risk_is_computed_in_python():
    result = only(run(stock_request(), Fakes()))
    assert result["plan"]["reward_risk"] == pytest.approx(1.5)
    assert only(run(stock_request(horizon="swing"), Fakes()))["plan"]["reward_risk"] is None


# =========================================================================== Gemini review follow-up (AZ-1 to AZ-11)

class BenchFakes(BarFakes):
    """BarFakes with their own SPY daily bars."""

    def __init__(self, *, bench, **kwargs):
        super().__init__(**kwargs)
        self.bench = bench

    async def bars(self, symbol, horizon, interval, *, start, end, db_path):
        if symbol == "SPY":
            self.calls["bars"] += 1
            return {"bars": self.bench, "interval_minutes": 390}
        return await super().bars(symbol, horizon, interval, start=start, end=end, db_path=db_path)


def _black_scholes_call(spot, strike, days, iv, rate=0.04):
    """(price, theta per calendar day)"""
    def cdf(x):
        return 0.5 * (1 + math.erf(x / math.sqrt(2)))
    years = days / 365.0
    d1 = (math.log(spot / strike) + (rate + iv * iv / 2) * years) / (iv * math.sqrt(years))
    d2 = d1 - iv * math.sqrt(years)
    carry = rate * strike * math.exp(-rate * years) * cdf(d2)
    density = math.exp(-d1 * d1 / 2) / math.sqrt(2 * math.pi)
    return (spot * cdf(d1) - strike * math.exp(-rate * years) * cdf(d2),
            (-spot * density * iv / (2 * math.sqrt(years)) - carry) / 365.0)


def _leaps_result(strike=50.0, iv=0.35, **over):
    days = (date.fromisoformat(LEAPS) - NOW.date()).days
    price, theta = _black_scholes_call(50.01, strike, days, iv)
    chain = leaps_chain(strike=strike, bid=round(price - 0.05, 2), ask=round(price + 0.05, 2), theta=theta, imp_vol=iv,
                        delta=0.55)
    flat = daily_bars(count=1300, start=50.0, end=50.0)
    return only(run(leaps_request(strike=strike, mode="stock_only", **over),
                    BenchFakes(daily=rising(), bench=flat, chain=chain)))


# --------------------------------------------------------------------------- AZ-1: LEAPS decay

@pytest.mark.parametrize("iv", [0.20, 0.35, 0.60])
def test_az1_a_realistic_at_the_money_leaps_can_be_do(iv):
    result = _leaps_result(iv=iv)
    option = result["facts"]["option"]
    assert 30 < option["theta_hold_pct"] < analyzer.LEAPS_THETA_COST_PCT
    assert option["hold_days_used"] == option["dte"] - analyzer.LEAPS_ROLL_DTE      # rolled, not held to expiry
    assert result["verdict"] == "do", flaws(result)


def test_az1_a_leaps_that_is_mostly_time_decay_still_waits():
    result = _leaps_result(strike=62.0, iv=0.30)
    assert result["verdict"] == "wait" and "time decay" in flaws(result).lower()
    assert "planned roll" in flaws(result)


def test_az1_short_dated_decay_keeps_its_threshold():
    decay = _option_result(option_request(horizon="swing", hold_days=7), theta=-0.09, ask=1.05, bid=1.03)
    assert decay["verdict"] == "wait" and "time decay" in flaws(decay).lower()


# --------------------------------------------------------------------------- AZ-2: figures in model text

def _known(request_body):
    fakes = Fakes(ask=model_reply(("do", 0.8)), model_configured=True)
    run(request_body, fakes)
    payload = fakes.payloads[0]["targets"][0]
    return analyzer.known_figures(payload), analyzer.known_figures(payload, money=True)


def _known_stock():
    return _known(stock_request(horizon="intraday"))


def _known_option():
    return _known(option_request())


@pytest.mark.parametrize("known", [_known_stock, _known_option])
@pytest.mark.parametrize("text", [
    "Target $100 on AAPL.", "Target $200 on AAPL.", "Target $35 on option.", "Stock hits $115.",
    "Price target $500M on breakout.", "Revenue rose $2.5B.", "Revenue rose $2.5 billion.", "RSI is 30.",
    "A $200 day trade.", "Sales fell 37 percent."])
def test_az2_invented_figures_are_caught(known, text):
    assert analyzer.unknown_figures(text, *known()) is True


@pytest.mark.parametrize("text", [
    "Intraday 15m trend is up.", "A 1m scalp.", "Use the 5m and 1h charts.", "Wait for regular hours at 09:30 ET.",
    "0DTE must flatten by 15:30 ET.", "SMA 20 is rising.", "The 200 SMA holds.", "Price holds the EMA 50.",
    "RSI(14) is neutral.", "It lags the S&P 500.", "Risk is 1% of equity."])
def test_az2_times_intervals_and_indicator_names_are_not_figures(text):
    assert analyzer.unknown_figures(text, *_known_stock()) is False


def test_az2_a_scaled_figure_from_the_news_may_be_repeated_but_not_rescaled():
    known = analyzer.known_figures({"summary": "Revenue rose to $2.5B at 09:30 ET, above the 200-day average."})
    assert analyzer.unknown_figures("Revenue of $2.5B helps.", known) is False
    assert analyzer.unknown_figures("Revenue of $2.5 billion helps.", known) is False
    for invented in ("Target $2.50.", "RSI is 30.", "Target $200.", "Revenue of $2.5M."):
        assert analyzer.unknown_figures(invented, known) is True


def test_az2_supplied_dollar_amounts_may_be_repeated():
    for text in ("Buy near $50.02.", "The premium at risk is $105.", "Stop at $0.68.", "Volume is above 2M shares."):
        assert analyzer.unknown_figures(text, *_known_option()) is False, text


def test_az2_fractions_match_percentages_only():
    assert analyzer.unknown_figures("Stop is 35% of premium.", {0.35}) is False
    assert analyzer.unknown_figures("Stop is 35.4% of premium.", {0.35}) is True
    assert analyzer.unknown_figures("Stop at 35.", {0.35}) is True


# --------------------------------------------------------------------------- AZ-3: quote age in regular hours

def _wide_quote(age_ms):
    stamp = NOW_MS - age_ms
    return stock_quote(bid=49.50, ask=50.50, quote_time_ms=stamp, time=stamp, recv_ts_ms=stamp)


def test_az3_a_wide_regular_hours_spread_a_few_seconds_old_is_real():
    swing = only(run(stock_request(horizon="swing"), Fakes(quote=_wide_quote(6_000))))
    assert swing["verdict"] == "avoid" and "spread_pct_too_wide" in codes(swing)
    long_term = only(run(stock_request(horizon="long_term"), BarFakes(daily=rising(), quote=_wide_quote(6_000))))
    assert long_term["verdict"] != "do"
    assert any(f["severity"] == "medium" and "spread" in f["text"] for f in long_term["flaws"])


@pytest.mark.parametrize("age_ms", [6 * 60_000, 20 * 3_600_000])
def test_az3_an_old_quote_in_regular_hours_needs_a_fresh_quote_not_regular_hours(age_ms):
    result = only(run(stock_request(horizon="swing"), Fakes(quote=_wide_quote(age_ms))))
    assert result["verdict"] == "wait" and "spread_unconfirmed" in codes(result)
    text = json.dumps([result["gate"], result["assessment"], result["would_change_if"], result["flaws"]]).lower()
    assert "in regular hours" not in text and "regular-hours quote" not in text and "fresh" in text


def test_az3_a_quote_from_before_the_open_is_not_regular_hours_evidence():
    just_open = datetime(2026, 12, 16, 14, 31, tzinfo=UTC)          # 09:31 ET
    stamp = int(just_open.timestamp() * 1000) - 90_000              # 09:29:30 ET
    quote = stock_quote(bid=49.50, ask=50.50, quote_time_ms=stamp, time=stamp, recv_ts_ms=stamp)
    why = analyzer.quote_unconfirmed(quote, just_open, analyzer.RELAXED_QUOTE_AGE_MS)
    assert "before today's open" in why


# --------------------------------------------------------------------------- AZ-4: the SPY benchmark

def _stale_spy():
    return [b for b in rising() if b["timestamp"] < "2026-07-01"]


@pytest.mark.parametrize("bench, code", [(_stale_spy, "stale_history"), (list, "history_missing"),
                                         (lambda: rising(60), "history_missing")])
@pytest.mark.parametrize("ai", [False, True])
def test_az4_a_bad_benchmark_is_insufficient_data(bench, code, ai):
    model = dict(ask=model_reply(("do", 0.9)), model_configured=True) if ai else {}
    fakes = BenchFakes(daily=rising(), bench=bench(), **model)
    result = only(run(stock_request(horizon="long_term"), fakes))
    assert result["verdict"] == "wait" and code in codes(result)
    assert result["assessment"]["category"] == "insufficient_data"
    assert "SPY" in result["assessment"]["primary_reason"] and "SPY" in coverage(result)
    assert result["assessment"]["data"]["status"] in ("stale_history", "missing_history")
    assert result["facts"]["long_term"]["relative_1y_pct"] is None
    assert result["facts"]["long_term"]["benchmark_return_1y_pct"] is None
    assert fakes.calls["ask"] == 0


def test_az4_a_stale_stock_is_not_compared_with_a_fresh_benchmark():
    result = only(run(stock_request(horizon="long_term"), BenchFakes(daily=_stale_spy(), bench=rising())))
    assert result["verdict"] == "wait" and result["facts"]["long_term"]["relative_1y_pct"] is None


def test_az4_spy_itself_reports_its_own_history_once():
    request = stock_request(horizon="long_term", targets=[{"kind": "stock", "symbol": "SPY", "side": "long"}])
    result = only(run(request, BenchFakes(daily=rising(), bench=_stale_spy(), quote=stock_quote(id="SPY"))))
    assert codes(result).count("stale_history") == 1


# --------------------------------------------------------------------------- AZ-5: option roots

def test_az5_an_option_belongs_to_its_own_underlying():
    held = [{"symbol": code, "shares": 5, "instrument": "OPTION", "value": 10_000.0}
            for code in ("MSFT261224C00400000", "GOOGL261224C00200000", "MS1261224C00100000")]
    account = {"equity": 100_000.0, "risk_level": "balanced", "positions": held[:2]}
    for symbol in ("MS", "GOOG", "M", "GOO"):
        assert analyzer.holding_facts(account, symbol) is None
        assert analyzer.held_exposure(account, symbol) == "none"
    assert analyzer.held_exposure(account, "MSFT") == "up"
    # An adjusted root is still this underlying (direction not readable), and a padded OSI code parses in full.
    assert analyzer.held_exposure({**account, "positions": held[2:]}, "MS") == "unknown"
    padded = {**held[0], "symbol": "MS    261224P00100000"}
    assert analyzer.held_exposure({**account, "positions": [padded]}, "MS") == "down"
    assert analyzer.held_exposure({**account, "positions": [padded]}, "MSFT") == "none"


# --------------------------------------------------------------------------- AZ-6: chain-level delay

def test_az6_a_wide_spread_on_a_delayed_chain_is_not_confirmed():
    row = option_row(bid=0.50, ask=1.50, delayed=False)
    chain = {"spot": 50.01, "spot_time": NOW_MS - 500, "source": "Webull sandbox", "delayed": True, "contracts": [row]}
    result = only(run(option_request(), Fakes(chain=chain)))
    assert "spread_unconfirmed" in codes(result) and "spread_pct_too_wide" not in codes(result)
    assert result["verdict"] == "wait" and result["assessment"]["market"]["data_only"] is True
    assert "regular hours" not in " ".join(f["detail"] for f in result["gate"]["failures"])
    target = {"kind": "option", "underlying": "AAPL", "expiry": EXPIRY, "strike": 51.0, "right": "call"}
    direct = analyzer.option_gate(row, spot=50.01, spot_time_ms=NOW_MS - 500, target=target, now=NOW, chain=chain)
    assert "spread_unconfirmed" in [f["code"] for f in direct]


# --------------------------------------------------------------------------- AZ-7: provider status

def test_az7_a_failed_refresh_of_complete_history_is_not_a_data_fault():
    class Limited(BarFakes):
        async def bars(self, *args, **kwargs):
            out = await super().bars(*args, **kwargs)
            return {**out, "history_meta": {"status": "rate_limited", "source": "schwab", "recovered": False,
                                            "stale": False, "stale_reason": None, "retryable": True,
                                            "http_status": 429, "detail": "Schwab rate limit reached."}}
    result = only(run(stock_request(), Limited()))
    assert result["verdict"] == "do" and result["assessment"]["data"]["status"] == "partial"
    assert "rate limit" in coverage(result).lower()
    empty = only(run(stock_request(), Limited(daily=[], primary=[])))
    assert empty["verdict"] == "wait" and empty["assessment"]["data"]["status"] == "rate_limited"


# --------------------------------------------------------------------------- AZ-8: 0DTE before the open

def test_az8_a_zero_dte_contract_before_the_open_waits_for_the_session():
    now = datetime(2026, 12, 16, 13, 0, tzinfo=UTC)          # 08:00 ET
    stamp = int(now.timestamp() * 1000) - 500
    code = analyzer.option_code("AAPL", "2026-12-16", 51.0, "call")
    row = option_row(symbol=code, expiry="2026-12-16", quote_time_ms=stamp, time=stamp, recv_ts_ms=stamp)
    fakes = Fakes(now=now, quote=stock_quote(quote_time_ms=stamp, time=stamp, recv_ts_ms=stamp),
                  chain={"spot": 50.01, "spot_time": stamp, "contracts": [row]})
    request = option_request(targets=[{"kind": "option", "underlying": "AAPL", "expiry": "2026-12-16", "strike": 51.0,
                                       "right": "call"}])
    result = only(run(request, fakes))
    failure = next(f for f in result["gate"]["failures"] if f["code"] == "zero_dte_session_closed")
    assert failure["label"] == "0DTE session not open"
    assert result["verdict"] == "wait" and result["assessment"]["category"] == "market_closed"
    assert any("09:30" in line and "0DTE" in line for line in result["would_change_if"])


# --------------------------------------------------------------------------- AZ-9: long-term conditions

def _long_term(way="up", news=None, **over):
    lt = {"trend": way, "return_1y_pct": 20.0, "relative_1y_pct": 5.0, "vs_sma200_pct": 5.0, "sma200": 48.0,
          "benchmark": "SPY", "history_years": 5.0}
    if way == "down":
        lt.update(return_1y_pct=-20.0, relative_1y_pct=-5.0, vs_sma200_pct=-5.0)
    return {"long_term": {**lt, **over}, "news": news or {"status": "no_news", "material": None}, "price": {}}


@pytest.mark.parametrize("way, over, news, words", [
    ("up", {"return_1y_pct": -3.0}, None, "one-year return turns positive"),
    ("down", {"return_1y_pct": 3.0}, None, "one-year return turns negative"),
    ("up", {"relative_1y_pct": -15.0}, None, "within 10 points of SPY"),
    ("down", {"relative_1y_pct": 15.0}, None, "lead over SPY"),
    ("up", {}, {"status": "judged", "material": True}, "material news")])
def test_az9_every_long_term_hold_names_what_would_clear_it(way, over, news, words):
    facts = _long_term(way, news, **over)
    assert analyzer.long_term_concern(facts["long_term"], facts["news"], way)
    target = {"kind": "stock", "symbol": "AAPL", "side": "long" if way == "up" else "short"}
    lines = analyzer.would_change_if_rules({"failures": []}, facts, "long_term", target=target)
    assert words.lower() in lines[0].lower(), lines
    clear = analyzer.would_change_if_rules({"failures": []}, _long_term(way), "long_term", target=target)
    assert lines[0] not in clear


def test_az9_bearish_long_term_flaws_mirror_the_bullish_ones():
    target = {"kind": "option", "underlying": "AAPL", "expiry": LEAPS, "strike": 50.0, "right": "put"}
    facts = _long_term("down", vs_sma200_pct=-30.0, relative_1y_pct=25.0)
    text = " | ".join(f["text"] for f in analyzer.long_term_flaws(target, set(), facts, "down"))
    assert "30% below its 200-day average" in text and "beats SPY by 25 points" in text


# --------------------------------------------------------------------------- AZ-10, AZ-11

def test_az10_a_failed_portfolio_read_never_says_the_size_does_not_fit():
    result = only(run(stock_request(), Fakes(account=None, evidence="failed")))
    reason = result["assessment"]["primary_reason"]
    assert result["verdict"] == "wait" and "size does not fit" not in reason
    assert "portfolio could not be read" in reason


def test_az11_deepening_that_finds_nothing_older_is_not_a_recovery():
    bars = rising(275)
    same = analyzer._classify_history_recovery({"source": "schwab"}, 275, bars, "1d", NOW, was_stale=False)
    assert same["recovered"] is False and same["status"] == "cached"
    assert analyzer._classify_history_recovery({"source": "schwab"}, 275, bars, "1d", NOW, was_stale=True)["recovered"]
    assert analyzer._classify_history_recovery({"source": "schwab"}, 200, bars, "1d", NOW, was_stale=False)["recovered"]


def test_az2_1_iso_dates_in_the_payload_do_not_vouch_for_figures():
    """AZ2-1 (Analyzer re-review): date parts from prior_date or a bar time must not make "$2026" a known figure."""
    from backend import analyzer
    known = analyzer.known_figures({"prior_date": "2026-12-15", "last_bar_time": "2026-12-16T15:30:00Z",
                                    "price": 190.5}, money=True)
    assert known == {190.5}
    assert analyzer.unknown_figures("Target $2026 on AAPL.", known)
    assert not analyzer.unknown_figures("Target $190.5 by 2026-12-20.", known)
