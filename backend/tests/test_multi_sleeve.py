"""Causal portfolio sizing, protective exits and paper integration for Prompt 93B."""

from datetime import UTC, date, datetime, timedelta
import math

import pytest

from backend import exits, multi_sleeve as ms, option_strategy, paper, paper_automation as pa, risk, standing, target_advisor
from backend.automation_engine import EntryEngine
from backend.tests.test_wave2_automation import trade
from backend.timeframes import session_bounds


AS_OF = datetime(2026, 12, 18, 21, tzinfo=UTC)


def bars(days=260, *, as_of=AS_OF, start=80, change=.24, amplitude=.60, pullback=0, step=timedelta(days=1)):
    result = []
    for i in range(days):
        close = start + change * i + amplitude * math.sin(i / 3) - pullback * max(0, i - days + 6) / 5
        result.append(dict(timestamp=as_of - (days - 1 - i) * step, open=close - .10,
                           high=close + .40, low=close - .40, close=close, volume=100_000))
    return result


def book(data, **kwargs):
    return ms.evaluate_portfolio(AS_OF, data, **(dict(equity=100_000, cash=100_000) | kwargs))


def test_risk_profiles_and_clamps():
    for level, vol, cap in (("conservative", .12, .04), ("balanced", .18, .07), ("aggressive", .24, .10)):
        config = ms.resolve_config(level)
        assert (config.target_vol, config.max_open_stop_risk) == (vol, cap)
        assert not config.options_sleeve_enabled and not config.ai_target_advisor_enabled
    config = ms.resolve_config("balanced", {"target_vol": 10, "max_open_stop_risk": 1, "min_hold_hours": 0,
                                            "momentum_stop_atr": 20, "reversion_stop_atr": 0})
    assert (config.target_vol, config.max_open_stop_risk, config.min_hold_hours) == (.30, .10, 24)
    assert (config.momentum_stop_atr, config.reversion_stop_atr) == (3, 2.5)


def test_causality_and_event_status():
    data = {"SPY": bars(), "XLK": bars(), "AAPL": bars(change=.30), "MSFT": bars(change=.27)}
    statuses = {"AAPL": {"blocked": True, "status": "blocked_earnings"},
                "MSFT": {"blocked": False, "status": "verified_clear"}}
    result = book(data, event_statuses=statuses)
    future = {"AAPL": [*data["AAPL"], dict(data["AAPL"][-1], timestamp=AS_OF + timedelta(seconds=1), close=1000)]}
    assert book(data | future, event_statuses=statuses) == result
    assert any(s["symbol"] == "AAPL" and s["event_status"] == "blocked_earnings" for s in result["skipped"])
    by_symbol = {p["symbol"]: p for p in result["entries"]}
    assert by_symbol["MSFT"]["event_status"] == "verified_clear"
    assert book(data, adverse_news={"AAPL": {}})["entries"]
    assert all(entry["symbol"] != "AAPL" for entry in book(data, adverse_news={"AAPL": {}})["entries"])
    assert {item["event_status"] for item in book(data)["entries"]} >= {"calendar_unavailable"}
    assert all(item["event_status"] == "etf_exempt" for item in result["entries"] if item["symbol"] in ("SPY", "XLK"))


def test_macro_rotation_and_total_defensive_quantity():
    calm = book({"SPY": bars(), "SHY": bars(days=10), "SGOV": bars(days=2)})
    storm = book({"SPY": bars(start=220, change=-.4, amplitude=9), "SHY": bars(days=10), "SGOV": bars(days=2)})
    assert calm["macro_regime"]["label"] == "risk_on"
    assert storm["macro_regime"]["label"] == "risk_off"
    assert storm["macro_regime"]["scalar"] < calm["macro_regime"]["scalar"]
    assert storm["defensive_allocation"]["symbol"] == "SHY"
    assert storm["defensive_allocation"]["quantity"] > 0
    assert all(e["symbol"] != "SHY" for e in storm["entries"])


def test_event_lookup_preserves_calendar_unavailability():
    def calendar(symbol, as_of, *, db_path, window_trading_days):
        assert (symbol, as_of, window_trading_days) == ("AAPL", AS_OF, 2)
        return None

    assert ms.read_event_status("AAPL", AS_OF, event_status_fn=calendar) == ms.UNAVAILABLE_EVENT
    assert ms.read_event_status("SPY", AS_OF, event_status_fn=calendar)["status"] == "etf_exempt"


def test_aggregate_stop_risk_includes_working_buys_and_exempts_cash_funds():
    held = {"OLD": {"quantity": 100, "entry_price": 100, "stop_price": 95, "sleeve": "momentum"},
            "SGOV": {"quantity": 50, "entry_price": 100, "stop_price": None, "sleeve": "defensive"}}
    result = book({"SPY": bars(), "AAPL": bars()}, open_positions=held, working_buy_risk=6_410)
    assert result["open_stop_risk_pct"] == pytest.approx(.0691)
    assert sum(entry["stop_risk_pct"] for entry in result["entries"]) <= .0009
    refused = book({"SPY": bars(), "AAPL": bars()}, open_positions=held, working_buy_risk=6_500)
    assert refused["remaining_risk_budget_pct"] == 0
    assert refused["entries"] == []
    assert risk.open_stop_risk("SGOV", 1, 5, 1, multiplier=100) == 400


def test_short_history_momentum_and_sector_relative_pullback():
    near = book({"SPY": bars(), "AAPL": bars(days=68, change=.4)})
    assert any(e["sleeve"] == "momentum" and e["symbol"] == "AAPL" for e in near["entries"])
    data = {"SPY": bars(), "XLK": bars(change=.30), "AAPL": bars(change=.38, pullback=6)}
    entry = next(e for e in book(data)["entries"] if e["symbol"] == "AAPL")
    assert entry["sleeve"] == "mean_reversion"
    assert entry["exit_profile"]["target_atr"] == 2.5
    assert entry["stop_distance"] == pytest.approx(2.5 * entry["thesis"]["atr"])


def test_hold_floor_and_protective_overrides():
    data = {"SPY": bars(), "AAPL": bars(start=180, change=-.2)}
    position = dict(quantity=10, entry_price=130, stop_price=124, sleeve="momentum", initial_risk=6,
                    opened_at=(AS_OF - timedelta(hours=1)).isoformat(),
                    min_hold_until=(AS_OF + timedelta(hours=23)).isoformat())
    assert book(data, open_positions={"AAPL": position})["exits"] == []
    expired = dict(position, min_hold_until=AS_OF.isoformat())
    assert book(data, open_positions={"AAPL": expired})["exits"][0]["reason"] == "momentum_rank_exit"
    stop = dict(position, stop_price=132)
    stop_exit = book(data, open_positions={"AAPL": stop})["exits"][0]
    assert (stop_exit["reason"], stop_exit["override_min_hold"]) == ("trailing_stop", True)
    news_exit = book(data, open_positions={"AAPL": position}, adverse_news={"AAPL": {}})["exits"][0]
    assert (news_exit["reason"], news_exit["override_min_hold"]) == ("adverse_news", True)
    event_exit = book(data, open_positions={"AAPL": position},
                      event_statuses={"AAPL": {"blocked": True, "trading_days_away": 0}})["exits"][0]
    assert (event_exit["reason"], event_exit["override_min_hold"]) == ("event_flatten", True)


def test_momentum_profile_moves_break_even_trails_and_scales():
    profile = ms.sleeve_profile("momentum", ms.resolve_config())
    initial = exits.open_state(profile, "long", 100, 12, 2)
    actions, moved = exits.step(profile, initial, {"open": 104, "high": 109, "low": 104, "close": 108},
                               exits.ExitContext(now=AS_OF, atr=2))
    assert moved.breakeven_done
    assert moved.stop == 103
    assert any(action.reason == "trailing_stop" for action in actions)
    actions, later = exits.step(profile, moved, {"open": 108, "high": 115, "low": 107, "close": 114},
                               exits.ExitContext(now=AS_OF, atr=2))
    assert [(a.reason, a.quantity) for a in actions if a.kind == "reduce"] == [("scale_out", 3)]
    assert later.remaining_quantity == 9


def test_daily_low_cannot_retroactively_trip_a_newly_ratcheted_stop():
    history = bars()
    history[-1] = dict(timestamp=AS_OF, open=130, high=140, low=129, close=138)
    held = dict(quantity=3, entry_price=130, initial_risk=7, stop_price=135, sleeve="momentum",
                opened_at=(AS_OF - timedelta(days=1)).isoformat(), min_hold_until=AS_OF.isoformat())
    result = book({"SPY": bars(), "AAPL": history}, open_positions={"AAPL": held})
    assert result["exits"] == []


def test_experimental_contract_range_full_premium_and_trading_day_cutoff():
    now = datetime(2026, 12, 18, 15, tzinfo=UTC)
    ms_now = risk.to_ms(now)
    quote = dict(symbol="VALID", expiry="2027-01-19", kind="CALL", strike=100, delta=.60, bid=1.99, ask=2.00,
                 bid_size=20, ask_size=20, open_interest=1000, volume=1000, quote_time_ms=ms_now, recv_ts_ms=ms_now)
    contracts = [dict(quote, symbol="ZERO", expiry="2026-12-18"), dict(quote, symbol="LOW", delta=.54),
                 dict(quote, symbol="FAR", expiry="2027-03-19"), quote]
    selected, gate, refused = option_strategy.select_contract(
        contracts, "CALL", 100, now=now, spot_time_ms=ms_now, allow_0dte=True, multi_day_options_sleeve=True)
    assert selected == quote and gate["ok"]
    assert refused == {"ZERO": ["multi_day_dte"], "LOW": ["multi_day_delta"], "FAR": ["multi_day_dte"]}
    sized = option_strategy.size_and_plan(quote, 2, 100_000, risk_pct=.01, now=now, multi_day_options_sleeve=True)
    assert sized["quantity"] == 4
    assert sized["exit_plan"].stop_loss == pytest.approx(1.10)
    assert sized["exit_plan"].time_cutoff == risk.option_time_cutoff(quote["expiry"], mode="day_before", now=now)
    assert sized["exit_plan"].time_cutoff.date() == date(2027, 1, 15)


def test_paper_entry_reserves_risk_and_records_thesis_at_actual_fill(temp_db, monkeypatch):
    class Clock(datetime):
        clock = datetime(2026, 12, 17, 19, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.clock.astimezone(tz) if tz else cls.clock

    monkeypatch.setattr(pa, "datetime", Clock)
    monkeypatch.setattr(paper, "datetime", Clock)
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    state = pa.start_automation(temp_db, pa.AutomationStart(
        symbols=["AAPL", "SPY"], symbol="AAPL", horizon="multi_sleeve", news_mode="off",
        risk_overrides={"max_open_stop_risk": .01}))
    run_id = state["run"]["id"]
    assert (state["horizon"], state["run"]["interval"]) == ("multi_sleeve", "1d")
    dates = [AS_OF.date() - timedelta(days=i) for i in reversed(range(380))]
    sessions = [bounds for day in dates if (bounds := session_bounds(day)) and bounds[1] <= AS_OF]
    with paper.transaction(temp_db) as connection:
        for symbol in ("AAPL", "SPY"):
            candles = bars(days=len(sessions))
            connection.executemany(
                """INSERT OR REPLACE INTO history_bars (symbol,interval,ts_ms,source,open,high,low,close,volume,session,fetched_at_ms)
                   VALUES (?,'1d',?,'schwab',?,?,?,?,?,'regular',?)""",
                [(symbol, risk.to_ms(opened), bar["open"], bar["high"], bar["low"], bar["close"], bar["volume"],
                  risk.to_ms(closed)) for (opened, closed), bar in zip(sessions, candles)])
    opened, _ = session_bounds(date(2026, 12, 21))
    Clock.clock = opened + timedelta(minutes=3)
    for symbol in ("AAPL", "SPY"):
        trade(temp_db, symbol, 141, Clock.clock)
    engine = EntryEngine(temp_db)
    results = engine.portfolio_pass(Clock.clock)
    assert any(status == "pending" and symbol == "AAPL" for _, symbol, _, status in results)
    assert engine.portfolio_pass(Clock.clock) == []
    with pa._reader(temp_db) as connection:
        row = connection.execute("SELECT * FROM automation_positions WHERE run=? AND symbol='AAPL'", (run_id,)).fetchone()
        assert row["status"] == "pending"
        assert pa._book_stop_risk(connection, "live") > 0
        assert connection.execute("SELECT COUNT(*) FROM position_theses").fetchone()[0] == 0
        assert not target_advisor._target_enabled(connection, run_id)
    Clock.clock += timedelta(seconds=10)
    trade(temp_db, "AAPL", 141, Clock.clock)
    paper.process_live_account(temp_db)
    pa.monitor_exits(temp_db, now=Clock.clock)
    public = pa.automation_state(temp_db, run_id)
    assert any(job.get("signal_label") == "momentum" for job in public["jobs"])
    with pa._reader(temp_db) as connection:
        opened_row = connection.execute("SELECT * FROM automation_positions WHERE id=?", (row["id"],)).fetchone()
        thesis = connection.execute("SELECT * FROM position_theses WHERE position_id=?", (row["id"],)).fetchone()
    assert opened_row["status"] == "open"
    assert thesis["sleeve"] == "momentum"
    assert datetime.fromisoformat(thesis["min_hold_until"]) - datetime.fromisoformat(opened_row["opened_at"]) == timedelta(hours=24)


def test_explicit_paper_opt_in_survives_standing_settings_round_trip(temp_db, monkeypatch):
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    first = pa.start_automation(temp_db, pa.AutomationStart(
        horizon="multi_sleeve", symbol="AAPL", multi_day_options_sleeve=True, ai_target_advisor_enabled=True,
        risk_overrides={"allow_0dte": 1}))
    run_id = first["run"]["id"]
    with pa._reader(temp_db) as connection:
        _, saved = standing.settings(connection, run_id)
        assert target_advisor._target_enabled(connection, run_id)
    pa.stop_automation(temp_db, run_id)
    restored = pa.start_automation(temp_db, pa.AutomationStart.model_validate(dict(saved, symbol="AAPL")))
    assert restored["multi_day_options_sleeve"]
    assert restored["ai_target_advisor_enabled"]
    assert not restored["allow_0dte"]


def _seed_schwab_daily(db_path, symbols, through_as_of):
    dates = [through_as_of.date() - timedelta(days=i) for i in reversed(range(380))]
    sessions = [bounds for day in dates if (bounds := session_bounds(day)) and bounds[1] <= through_as_of]
    with paper.transaction(db_path) as connection:
        for symbol in symbols:
            candles = bars(days=len(sessions), as_of=through_as_of)
            connection.executemany(
                """INSERT OR REPLACE INTO history_bars (symbol,interval,ts_ms,source,open,high,low,close,volume,session,fetched_at_ms)
                   VALUES (?,'1d',?,'schwab',?,?,?,?,?,'regular',?)""",
                [(symbol, risk.to_ms(opened), bar["open"], bar["high"], bar["low"], bar["close"], bar["volume"],
                  risk.to_ms(closed)) for (opened, closed), bar in zip(sessions, candles)])


def test_overnight_multi_sleeve_start_allocates_at_upcoming_open(temp_db, monkeypatch):
    """A Multi-Sleeve run started after the prior close (e.g. overnight after a holiday) trades at the next open."""
    prior_close = session_bounds(date(2026, 12, 24))[1]   # Christmas Eve early close 13:00 ET (18:00 UTC)
    mon_open, _ = session_bounds(date(2026, 12, 28))      # Monday Dec 28 09:30 ET (14:30 UTC)

    class Clock(datetime):
        clock = datetime(2026, 12, 28, 5, 14, 48, tzinfo=UTC)   # 00:14:48 ET (after Dec 24 close, before Dec 28 open)

        @classmethod
        def now(cls, tz=None):
            return cls.clock.astimezone(tz) if tz else cls.clock

    monkeypatch.setattr(pa, "datetime", Clock)
    monkeypatch.setattr(paper, "datetime", Clock)
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    state = pa.start_automation(temp_db, pa.AutomationStart(
        symbols=["AAPL", "SPY"], symbol="AAPL", horizon="multi_sleeve", news_mode="off"))
    assert state["multi_sleeve_status"]["evaluated_today"] is False
    _seed_schwab_daily(temp_db, ("AAPL", "SPY"), prior_close)

    Clock.clock = mon_open + timedelta(minutes=3)
    for symbol in ("AAPL", "SPY"):
        trade(temp_db, symbol, 141, Clock.clock)
    engine = EntryEngine(temp_db)
    results = engine.portfolio_pass(Clock.clock)
    assert any(status == "pending" and symbol == "AAPL" for _, symbol, _, status in results)
    # Idempotent inside the same 09:33-09:35 ET window.
    assert engine.portfolio_pass(Clock.clock + timedelta(seconds=30)) == []


def test_multi_sleeve_started_at_or_after_open_waits_for_next_session(temp_db, monkeypatch):
    """A Multi-Sleeve run started at or after today's regular open must not trade today's open."""
    prior_close = session_bounds(date(2026, 12, 24))[1]
    mon_open, _ = session_bounds(date(2026, 12, 28))

    class Clock(datetime):
        clock = mon_open + timedelta(minutes=1)   # 09:31 ET, after the 09:30 ET open

        @classmethod
        def now(cls, tz=None):
            return cls.clock.astimezone(tz) if tz else cls.clock

    monkeypatch.setattr(pa, "datetime", Clock)
    monkeypatch.setattr(paper, "datetime", Clock)
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    pa.start_automation(temp_db, pa.AutomationStart(
        symbols=["AAPL", "SPY"], symbol="AAPL", horizon="multi_sleeve", news_mode="off"))
    _seed_schwab_daily(temp_db, ("AAPL", "SPY"), prior_close)

    Clock.clock = mon_open + timedelta(minutes=3)
    for symbol in ("AAPL", "SPY"):
        trade(temp_db, symbol, 141, Clock.clock)
    engine = EntryEngine(temp_db)
    assert engine.portfolio_pass(Clock.clock) == []


def test_stale_spy_or_cold_history_defers_without_permanently_marking_open(temp_db, monkeypatch):
    """Stale SPY or empty bars must not trade or permanently burn the opening window before bars finish syncing."""
    prior_close = session_bounds(date(2026, 12, 24))[1]
    older_close = session_bounds(date(2026, 12, 23))[1]
    mon_open, _ = session_bounds(date(2026, 12, 28))

    class Clock(datetime):
        clock = datetime(2026, 12, 28, 5, 14, 48, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.clock.astimezone(tz) if tz else cls.clock

    monkeypatch.setattr(pa, "datetime", Clock)
    monkeypatch.setattr(paper, "datetime", Clock)
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    pa.start_automation(temp_db, pa.AutomationStart(
        symbols=["AAPL", "SPY"], symbol="AAPL", horizon="multi_sleeve", news_mode="off"))
    # AAPL is fresh through Dec 24, but SPY is stale (ends Dec 23): must NOT enter and must NOT mark evaluated.
    _seed_schwab_daily(temp_db, ("AAPL",), prior_close)
    _seed_schwab_daily(temp_db, ("SPY",), older_close)

    Clock.clock = mon_open + timedelta(minutes=3)
    for symbol in ("AAPL", "SPY"):
        trade(temp_db, symbol, 141, Clock.clock)
    engine = EntryEngine(temp_db)
    assert engine.portfolio_pass(Clock.clock) == []

    # Once SPY's Dec 24 bar lands inside the same 09:33-09:35 ET window, the next pass allocates cleanly.
    _seed_schwab_daily(temp_db, ("SPY",), prior_close)
    Clock.clock = mon_open + timedelta(minutes=3, seconds=30)
    for symbol in ("AAPL", "SPY"):
        trade(temp_db, symbol, 141, Clock.clock)
    results = engine.portfolio_pass(Clock.clock)
    assert any(status == "pending" and symbol == "AAPL" for _, symbol, _, status in results)


def test_multi_sleeve_entry_rechecks_run_floor_after_pause_resume(temp_db, monkeypatch):
    """If a run is paused and resumed at/after today's open while allocating, entry submission refuses."""
    prior_close = session_bounds(date(2026, 12, 24))[1]
    mon_open, _ = session_bounds(date(2026, 12, 28))

    class Clock(datetime):
        clock = datetime(2026, 12, 28, 5, 14, 48, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.clock.astimezone(tz) if tz else cls.clock

    monkeypatch.setattr(pa, "datetime", Clock)
    monkeypatch.setattr(paper, "datetime", Clock)
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    state = pa.start_automation(temp_db, pa.AutomationStart(
        symbols=["AAPL", "SPY"], symbol="AAPL", horizon="multi_sleeve", news_mode="off"))
    run_id = state["run"]["id"]
    _seed_schwab_daily(temp_db, ("AAPL", "SPY"), prior_close)

    # Simulate pause+resume at 09:33:10 ET (run_floor >= mon_open) just before entry claims.
    Clock.clock = mon_open + timedelta(minutes=3, seconds=10)
    with paper.transaction(temp_db) as connection:
        connection.execute("UPDATE paper_automation_runs SET resumed_at=? WHERE id=?", (paper.stamp(Clock.clock), run_id))
        run = dict(pa._run(connection, run_id))
        cfg = pa._settings(connection, run_id)
        version = standing.settings(connection, run_id)[0]
    entry = {"symbol": "AAPL", "sleeve": "momentum", "quantity": 10, "entry_price": 141.0, "stop_price": 135.0,
             "stop_distance": 6.0, "thesis": {"atr": 2.0}}
    status = pa._submit_multi_entry(temp_db, run, cfg, "balanced", entry,
                                    session_bounds(date(2026, 12, 24))[0].strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    mon_open, version, Clock.clock)
    assert status == "outside_run"


def test_route_exit_transactional_guard_blocks_stale_discretionary_exit(temp_db, monkeypatch):
    """When the transactional guard fails (e.g. run paused/resumed mid-pass), _route_exit leaves position open."""
    prior_close = session_bounds(date(2026, 12, 24))[1]
    mon_open, _ = session_bounds(date(2026, 12, 28))

    class Clock(datetime):
        clock = datetime(2026, 12, 28, 5, 14, 48, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.clock.astimezone(tz) if tz else cls.clock

    monkeypatch.setattr(pa, "datetime", Clock)
    monkeypatch.setattr(paper, "datetime", Clock)
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    state = pa.start_automation(temp_db, pa.AutomationStart(
        symbols=["AAPL", "SPY"], symbol="AAPL", horizon="multi_sleeve", news_mode="off"))
    run_id = state["run"]["id"]
    _seed_schwab_daily(temp_db, ("AAPL", "SPY"), prior_close)

    Clock.clock = mon_open + timedelta(minutes=3)
    for symbol in ("AAPL", "SPY"):
        trade(temp_db, symbol, 141, Clock.clock)
    engine = EntryEngine(temp_db)
    assert any(status == "pending" for _, _, _, status in engine.portfolio_pass(Clock.clock))
    Clock.clock += timedelta(seconds=10)
    trade(temp_db, "AAPL", 141, Clock.clock)
    paper.process_live_account(temp_db)
    pa.monitor_exits(temp_db, now=Clock.clock)

    with pa._reader(temp_db) as c:
        row = dict(c.execute("SELECT * FROM automation_positions WHERE run=? AND symbol='AAPL'", (run_id,)).fetchone())
    assert row["status"] == "open"
    decision = risk.ExitDecision("exit", "momentum_rank_exit", None, row["high_water"])
    result = pa._route_exit(temp_db, row, decision, {}, lambda *a, **k: None, Clock.clock, guard=lambda c: False)
    assert result == "outside_run"
    with pa._reader(temp_db) as c:
        after = c.execute("SELECT status, exit_attempts FROM automation_positions WHERE id=?", (row["id"],)).fetchone()
        sells = c.execute("SELECT COUNT(*) FROM paper_orders WHERE side='sell'").fetchone()[0]
    assert (after["status"], after["exit_attempts"], sells) == ("open", 0, 0)
