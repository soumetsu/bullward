"""Prompt 101. Offline synthetic fills, point-in-time evidence and v22 compatibility."""

from dataclasses import replace
from datetime import date, timedelta
import json
import re
import sys
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from backend import database, sim_lab as lab, sim_lab_ai, sim_lab_routes
from backend.paper import transaction
from backend.sim_lab_book import trial_risk
from backend.sim_lab_metrics import sessions
from backend.sim_lab_signals import SignalSelector, strength_of
from backend.timeframes import session_bounds


PROFILE = "00000000-0000-4000-8000-000000000001"
DAYS = sessions(date(2024, 1, 2), date(2026, 12, 15))


def bar(day, price=100., *, close=None, low=None, high=None):
    at = session_bounds(day)[0]
    close = close if close is not None else price
    return dict(timestamp=at.isoformat(), ts_ms=int(at.timestamp() * 1000), open=price,
                high=high if high is not None else max(price, close) + .2,
                low=low if low is not None else min(price, close) - .2, close=close,
                volume=500_000, ended=True)


def daily(days, price=100.):
    return [bar(d, price) for d in days]


def run(data, symbols, *, cfg=None, days=None, actions=None, engine="multi_sleeve", **kwargs):
    days = days or DAYS[:6]
    return lab.simulate_window(
        data, symbols=symbols, engine=engine, interval="1d",
        start_date=days[0], end_date=days[-1], config=cfg, _actions=actions, **kwargs)


def cached_db(tmp_path, bars):
    db = tmp_path / "lab.sqlite3"
    database.migrate_database(db)
    with transaction(db) as conn:
        for symbol, series in bars.items():
            conn.executemany(
                """INSERT INTO history_bars
                   (symbol, interval, ts_ms, source, open, high, low, close, volume, session, adjusted, fetched_at_ms)
                   VALUES (?, '1d', ?, 'schwab', ?, ?, ?, ?, ?, 'regular', 1, ?)""",
                [(symbol, b["ts_ms"], b["open"], b["high"], b["low"], b["close"], b["volume"], b["ts_ms"])
                 for b in series])
    return db


def payload(days, **params):
    return dict(profile_id=PROFILE, name="test", engine="single_strategy", granularity="continuous",
                interval="1d", symbols=["AAA"], start_date=str(days[0]), end_date=str(days[-1]),
                max_runs=1, window_days=2, workers=1) | params


def scripted(monkeypatch, decisions, seen=None):
    it = iter(decisions)
    def evaluate(at, bars, **kwargs):
        if seen is not None:
            seen.append((at, bars, kwargs))
        return next(it, {})
    monkeypatch.setattr(lab.multi_sleeve, "evaluate_portfolio", evaluate)
    # These decisions have no market regime or 60-day history. The Lab's own limits still apply.
    monkeypatch.setattr(lab.multi_sleeve, "entry_capacity", lambda *args, **kwargs: (10**9, None))


def buy(sym="AAA", qty=20, distance=3., **kw):
    return dict(symbol=sym, quantity=qty, sleeve="momentum", stop_distance=distance, score=.88) | kw


def test_continuous_api_v22_multiyear_first_open_missing_and_no_false_dividends(tmp_path, monkeypatch):
    days = DAYS[:420]
    warm_start = lab._warmup_start(days[0], "1d")
    warm = daily(sessions(warm_start, days[0] - timedelta(days=1)))
    series = daily(days)
    spy = [bar(days[0], 80., close=100.), *daily(days[1:])]
    db = cached_db(tmp_path, {"AAA": warm + series, "SPY": warm + spy})
    seen = []
    def load(db_path, symbols, start, end, *, profile_id, interval):
        seen.append((symbols, start, end, profile_id, interval))
        return {"events": {str(days[1]): {"SPY": {"cash": 2.}}}, "errors": []}
    monkeypatch.setattr(lab, "_load_actions", load)
    req = sim_lab_routes.ExperimentCreate(**payload(days))
    exp = lab.start_experiment(db, **(req.model_dump() | {"profile_id": PROFILE}), synchronous=True)
    assert exp["status"] == "completed", exp["error"]
    assert exp["granularity"] == "continuous" and exp["config"]["continuous"]
    assert lab.list_experiments(db, PROFILE)[0]["granularity"] == "continuous"
    with lab._reader(db) as conn:
        assert conn.execute("SELECT granularity FROM sim_experiments").fetchone()[0] == "multi_day"
    assert len(exp["runs"]) == 1
    detail = lab.get_run_detail(db, exp["runs"][0]["id"])
    assert len(detail["curve"]) == 400
    bench = detail["metrics"]["benchmark"]
    assert bench["sessions"] == 420 and bench["checks"]["coverage"]
    assert detail["curve"][0]["spy_equity"] == 31_250
    assert bench["spy_price_return_pct"] == 25 and bench["spy_return_pct"] == 27.5
    assert seen == [(["AAA", "SPY"], warm_start, days[-1], PROFILE, "1d")]
    with pytest.raises(ValidationError):
        sim_lab_routes.ExperimentCreate(**payload(days, _actions={}))
    for key in ("actions", "_actions", "events", "coverage_errors", "history_only", "peak_equity"):
        with pytest.raises(lab.SimLabError):
            lab.start_experiment(db, **payload(days, compare_config={key: {}}), synchronous=True)
    short = run({"AAA": series[1:3], "SPY": spy[:3]}, ["AAA"], engine="single_strategy")
    assert short["metrics"]["truncated"] and short["metrics"]["missing_sessions"] == 4
    assert short["metrics"]["benchmark"]["status"] == "insufficient_data"
    assert short["metrics"]["dividend_income"] == 0 and short["metrics"]["spy_return_pct"] is None


def test_windows_nonoverlap_and_legacy_summary_without_rewriting_saved_data(tmp_path, monkeypatch):
    days = DAYS[:7]
    assert lab.plan_windows(days, granularity="walk_forward", window_days=3) == [
        (days[0], days[2]), (days[3], days[5]), (days[6], days[6])]
    assert lab.plan_windows(days, granularity="continuous", max_runs=1) == [(days[0], days[6])]
    db = cached_db(tmp_path, {"AAA": daily(days), "SPY": daily(days)})
    monkeypatch.setattr(lab, "_load_actions", lambda *args, **kwargs: dict(events={}, errors=[]))
    exp = lab.start_experiment(db, **payload(days, granularity="walk_forward", max_runs=2), synchronous=True)
    var = exp["summary"]["variants"]["baseline"]
    assert var["total_net_pnl"] is None and var["coverage"]["truncated"]
    assert var["coverage"]["gap_sessions"] == 3 and not var["coverage"]["overlap"]
    with transaction(db) as conn:
        ids = [r["id"] for r in exp["runs"]]
        conn.execute("UPDATE sim_runs SET start_date=? WHERE id=?", (str(days[1]), ids[1]))
        conn.execute("""UPDATE sim_runs SET metrics_json='{"ai_lift_pnl":999}'""")
        conn.execute("""UPDATE sim_experiments SET summary_json='{"variants":{"baseline":{"total_net_pnl":999}}}'""")
        for i, net in enumerate((12., -2., -5.)):
            conn.execute("""INSERT INTO sim_trades(run_id,symbol,instrument,side,entry_time,exit_time,entry_price,
                         exit_price,quantity,realized_pnl,exit_reason) VALUES(?,'AAA','stock','long','a','b',10,12,1,?,'x')""",
                         (ids[i // 2], net))
    item = lab.get_experiment(db, exp["id"])
    variant = item["summary"]["variants"]["baseline"]
    assert variant["coverage"]["overlap_sessions"] == 1 and variant["coverage"]["unverified"]
    assert variant["pooled_profit_factor"] == 2 and variant["total_net_pnl"] is None
    assert lab.list_experiments(db, PROFILE)[0]["summary"]["variants"]["baseline"]["coverage"]["overlap"]
    assert lab.get_run_detail(db, ids[0])["metrics"]["ai_lift_pnl"] is None
    with lab._reader(db) as conn:
        assert json.loads(conn.execute("SELECT metrics_json FROM sim_runs LIMIT 1").fetchone()[0]) == {"ai_lift_pnl": 999}


def test_actions_fifo_cash_after_pay_date_and_split_before_ex_date_exit(monkeypatch):
    days = DAYS[:6]
    data = {"SPY": daily(days[:2]) + daily(days[2:], 50.)}
    actions = dict(events={
        str(days[0]): {"SPY": dict(cash=6., split=2.)},
        str(days[2]): {"SPY": dict(cash=1., split=2., pay_date=str(days[4]))}}, errors=[])
    seen = []
    scripted(monkeypatch, [
        dict(entries=[buy("SPY", qty=25)]),
        dict(exits=[dict(symbol="SPY", quantity=5, reason="partial")]),
        dict(exits=[dict(symbol="SPY", reason="out")])], seen)
    result = run(data, ["SPY"], actions=actions)
    curve, m = result["curve"], result["metrics"]
    assert curve[2]["receivable"] == curve[3]["receivable"] == 50
    assert curve[4]["receivable"] == 0 and curve[4]["cash"] - curve[3]["cash"] == pytest.approx(50.)
    assert [t["quantity"] for t in result["trades"]] == [10, 40]
    assert m["total_trades"] == 1 and m["dividend_income"] == 50
    assert seen[2][2]["open_positions"]["SPY"]["quantity"] == 40
    assert seen[2][1]["SPY"][0]["close"] == 50
    assert m["benchmark"]["spy_return_pct"] == 2 and m["benchmark"]["spy_price_return_pct"] == 0
    assert m["gross_pnl"] == pytest.approx(50)
    assert m["net_pnl_usd"] == pytest.approx(sum(t["realized_pnl"] for t in result["trades"]))
    assert m["total_costs"] == pytest.approx(m["fees"] + m["spread_cost"] + m["slippage_cost"], abs=.000002)
    assert m["by_playbook"][0]["net_pnl"] == pytest.approx(m["net_pnl_usd"], abs=.0001)
    assert m["turnover_pct"] > 0 and m["exposure_pct"] > 0


def test_incremental_trial_core_topups_partial_exit_and_reference_isolation(monkeypatch):
    days = DAYS[:6]
    data = {sym: daily(days) for sym in ("SPY", "AAA", "XLK", "SGOV")}
    seen = []
    core = buy("SPY", qty=50, distance=1., sleeve="spy_core", target_weight=.2)
    scripted(monkeypatch, [
        dict(entries=[core, buy("XLK")]), dict(entries=[core]),
        dict(exits=[dict(symbol="SPY", reason="rebalance", quantity=10)]),
        dict(entries=[core])], seen)
    result = run(data, ["AAA"], cfg={"variant": "D", "risk_level": "aggressive"})
    for _, bars, args in seen:
        assert args["history_only"] and args["variant"] == "D"
        assert args["entry_symbols"] == {"AAA"} and "XLK" in bars
        assert args["entry_state"] is seen[0][2]["entry_state"]
    assert seen[0][2]["peak_equity"] == 25_000
    assert all(t["symbol"] == "SPY" for t in result["trades"])
    assert seen[2][2]["open_positions"]["SPY"]["shares"] == 100
    assert seen[3][2]["open_positions"]["SPY"]["shares"] == 90
    assert 99 < sum(t["quantity"] for t in result["trades"] if t["exit_reason"] == "window_end") <= 150
    assert result["trades"][0]["quantity"] == 10
    assert result["metrics"]["total_trades"] == 3
    assert result["metrics"]["by_playbook"][0]["playbook"] == "spy_core"


@pytest.mark.parametrize("variant,limit", [("B", 50), ("C", 50), ("D", 150)])
def test_core_caps_and_delay(monkeypatch, variant, limit):
    days = DAYS[:6]
    data = {"SPY": daily(days), "AAA": daily(days)}
    scripted(monkeypatch, [dict(entries=[buy("SPY", qty=999, distance=1., sleeve="spy_core", target_weight=.99)])])
    result = run(data, ["AAA"], cfg={"variant": variant, "delay_bars": 1})
    assert result["trades"][0]["entry_time"][:10] == str(days[2])
    assert limit - 1 <= result["trades"][0]["quantity"] <= limit


def test_stop_risk_and_price_limits_rechecked_per_fill(monkeypatch):
    data = {s: daily(DAYS[:6]) for s in ("AAA", "BBB", "CCC", "SPY")}
    data["AAA"][1] = bar(DAYS[1], 200.)
    scripted(monkeypatch, [dict(entries=[buy("AAA", 99, 10, limit_price=101),
                                        buy("BBB", 99, 11), buy("CCC", 99, 11)])])
    result = run(data, ["AAA", "BBB", "CCC"], cfg={"variant": "D", "max_open_stop_risk": .01})
    assert result["metrics"]["entry_skips"] == {"limit_price": 1, "aggregate_risk": 1}
    assert result["trades"][0]["quantity"] == 22
    cfg = lab.multi_sleeve.resolve_config("aggressive")
    assert trial_risk(cfg, 25_000, 1, "C") == pytest.approx(.015)
    assert trial_risk(cfg, 50_000, 1, "D") == pytest.approx(.01)
    assert trial_risk(cfg, 100_000, 1, "D") == pytest.approx(.0075)
    assert trial_risk(lab.multi_sleeve.resolve_config("conservative"), 25_000, 1, "D") == .005


def test_daily_loss_latches_at_open_but_never_blocks_allocator_exit(monkeypatch):
    days = DAYS[:6]
    data = {s: daily(days) for s in ("AAA", "BBB", "SPY")}
    data["AAA"][2] = bar(days[2], 97., close=97.)
    data["AAA"][3] = bar(days[3], 97.)
    seen = []
    scripted(monkeypatch, [
        dict(entries=[buy("AAA", 48, 5.)]), dict(entries=[buy("BBB")]),
        dict(exits=[dict(symbol="AAA", reason="allocator_exit")], entries=[buy("BBB")])], seen)
    result = run(data, ["AAA", "BBB"], cfg={"daily_loss_limit": .003})
    assert all(not set(args).intersection({"variant", "entry_state", "history_only", "entry_symbols"})
               for _, _, args in seen)
    assert result["metrics"]["entry_skips"]["daily_loss"] == 2
    assert len(result["trades"]) == 1
    assert result["trades"][0]["exit_reason"] == "allocator_exit"
    assert result["trades"][0]["exit_time"][:10] == str(days[3])


def test_missing_intended_open_expires_order_instead_of_late_fill(monkeypatch):
    days = DAYS[:6]
    data = {"AAA": daily(days), "SPY": daily(days)}
    data["AAA"][1].update(ended=False, open=1., low=1.)
    data["AAA"][2] = bar(days[2], 101.)
    scripted(monkeypatch, [dict(entries=[buy()])])
    result = run(data, ["AAA"], cfg={"multi_sleeve_overrides": {"defensive_etfs": []}})
    assert not result["trades"] and result["metrics"]["entry_skips"]["expired"] == 1
    assert result["metrics"]["missing_sessions"] == 1
    assert not result["metrics"]["benchmark"]["checks"]["coverage"]


def test_defensive_targets_cash_and_unknown_pay_date(monkeypatch):
    days = DAYS[:6]
    data = {s: daily(days) for s in ("SGOV", "AAA", "SPY")}
    seen = []
    scripted(monkeypatch, [
        dict(defensive_allocation=dict(symbol="SGOV", quantity=10, target_weight=.04)),
        dict(defensive_allocation=dict(symbol="SGOV", quantity=20, target_weight=.08)),
        dict(defensive_allocation=dict(symbol="SGOV", quantity=4, target_weight=.016)),
        dict(defensive_allocation=dict(symbol="SGOV", quantity=0, target_weight=0))], seen)
    result = run(data, ["AAA"], actions=dict(events={str(days[2]): {"SGOV": {"cash": 2.}}}, errors=[]))
    assert [s[2]["open_positions"].get("SGOV", {}).get("quantity") for s in seen] == [None, 10, 20, 4, None]
    m = result["metrics"]
    assert m["dividend_receivable"] == 20
    assert m["ending_cash"] + 20 == pytest.approx(m["ending_equity"], abs=.005)
    assert any("pay date" in reason for reason in m["coverage_errors"])


def test_confidence_votes_and_order_independent_selection(monkeypatch):
    from collections import Counter
    assert strength_of(dict(signal=1, confidence=0., score=1)) == 0.
    assert strength_of(dict(signal=1, votes={
        "a": dict(signal=1, strength=.4, weight=2), "b": dict(signal=1, confidence=.1, weight=1),
        "c": dict(signal=-1, confidence=.99)})) == pytest.approx(.3)
    hist = daily(DAYS[:35])
    now = session_bounds(DAYS[34])[1]
    def evaluate(spec, bars):
        return dict(signal=1, confidence=.81 if "macd" in str(spec).lower() else .12)
    monkeypatch.setattr(lab.signal_core.indicators, "evaluate_strategy", evaluate)
    for names in (["ema", "macd"], ["macd", "ema"]):
        selector = SignalSelector("auto_select", {"auto_strategies": names}, "swing", "1d")
        choice = selector.select("AAA", hist, now, Counter())
        assert choice["playbook"] == "macd" and choice["strength"] == .81
    monkeypatch.setattr(lab.signal_core.indicators, "evaluate_strategy", lambda *args: dict(signal=1, confidence=.5))
    for names in (["ema", "macd"], ["macd", "ema"]):
        selector = SignalSelector("auto_select", {"auto_strategies": names}, "swing", "1d")
        assert selector.select("AAA", hist, now, Counter())["playbook"] == "ema"


@pytest.mark.parametrize("engine", ["single_strategy", "auto_select", "options_sim", "legacy_intraday"])
def test_selector_requires_reset_and_post_exit_cooldown(monkeypatch, engine):
    from collections import Counter
    def ev(hist, *args, **kwargs):
        signal = int(len(hist) not in (29, 32, 35))
        return dict(signal=signal, score=.89, primary_strategy="open_dip_reclaim")
    monkeypatch.setattr(lab.legacy_intraday, "evaluate_ensemble", ev)
    monkeypatch.setattr(lab.signal_core.indicators, "evaluate_strategy", lambda spec, hist: ev(hist))
    selector = SignalSelector(engine, {"fresh_entries": True, "cooldown_bars": 2}, "swing", "1d")
    skips = Counter()
    def observed(n):
        return selector.select("AAA", daily(DAYS[:n]), session_bounds(DAYS[n - 1])[1], skips)
    assert observed(30)
    assert observed(31) is None
    selector.exited("AAA", session_bounds(DAYS[30])[1])
    assert observed(32) is None and observed(33) is None and observed(34) is None
    assert observed(35) is None and observed(36)
    assert skips["cooldown"] and skips["not_rearmed"]


def test_real_pullback_is_not_a_continuation(monkeypatch):
    from collections import Counter
    monkeypatch.setattr(lab.signal_core.indicators, "evaluate_strategy",
                        lambda spec, hist: dict(signal=1, confidence=.55 if len(hist) <= 30 else .75))
    selector = SignalSelector("single_strategy", {"fresh_entries": True, "strategy": "ema_pullback"}, "swing", "1d")
    skips = Counter()
    assert selector.select("AAA", daily(DAYS[:30]), session_bounds(DAYS[29])[1], skips) is None
    assert skips["ema_pullback_continuation"] == 1
    assert selector.select("AAA", daily(DAYS[:31]), session_bounds(DAYS[30])[1], skips)["playbook"] == "ema_pullback"


def test_actual_gap_and_go_distinguishes_flat_continuation():
    from backend.sim_lab_signals import _gap_pullback
    bars = [bar(DAYS[0]), bar(DAYS[1], 101.), bar(DAYS[1], 101., close=101.7)]
    bars[0]["timestamp"] = (session_bounds(DAYS[0])[1] - timedelta(minutes=15)).isoformat()
    bars[-1]["timestamp"] = (session_bounds(DAYS[1])[0] + timedelta(minutes=15)).isoformat()
    assert _gap_pullback(bars, "15m")
    bars[-1]["low"] = 101.
    assert not _gap_pullback(bars, "15m")
    bars[-1]["low"] = 100.7
    bars[1]["open"] = 100.
    assert not _gap_pullback(bars, "15m")


def test_friction_rejects_marginal_setup_and_modeled_options_never_qualify(monkeypatch):
    data = {s: daily(DAYS[:6]) for s in ("AAA", "SPY")}
    scripted(monkeypatch, [dict(entries=[buy(distance=.10)])])
    high = run(data, ["AAA"], cfg={"variant": "A"})
    assert not high["trades"] and high["metrics"]["entry_skips"]["friction_over_0.1R"] == 1
    options = run(data, ["AAA"], engine="options_sim", actions={"events": {}, "errors": []})
    m = options["metrics"]
    assert m["research_only"] and m["modeled_options"] and not m["benchmark"]["checks"]["coverage"]


def test_paid_cost_is_incremental_per_window_and_ai_lift_is_matched_portfolio_delta(monkeypatch, tmp_path):
    days = DAYS[30:36]
    data = {s: daily(DAYS[:36]) for s in ("AAA", "SPY")}
    db = cached_db(tmp_path, data)
    monkeypatch.setattr(lab, "_load_actions", lambda *args, **kwargs: dict(events={}, errors=[]))
    monkeypatch.setattr(lab.signal_core.indicators, "evaluate_strategy", lambda *args: dict(signal=1, confidence=.81))
    def mock_review(self, **kwargs):
        self.stats.spent_usd += .01125
        assert kwargs["signal_strength"] == .81
        return sim_lab_ai.SimTradeVerdict(decision="approve"), "mock"
    def mock_triage(self, **kwargs):
        self.stats.spent_usd += .0005
        return sim_lab_ai.SimStrategyTriage(), "mock"
    monkeypatch.setattr(sim_lab_ai.CausalAIAdvisor, "review_entry", mock_review)
    monkeypatch.setattr(sim_lab_ai.CausalAIAdvisor, "triage_session", mock_triage)
    exp = lab.start_experiment(db, **payload(days, granularity="multi_day", max_runs=3, ai_mode="paired_ab"),
                               synchronous=True)
    assert exp["status"] == "completed", exp["error"]
    paired = exp["summary"]["paired_ai"]
    assert paired["matched_runs"] == 3
    assert exp["ai_spent_usd"] == pytest.approx(.01175 * 3)
    assert paired["avg_lift_pnl"] == pytest.approx(-.01175)
    for pair in paired["pairs"]:
        assert pair["ai_lift_pnl"] == pytest.approx(-.01175)
        detail = lab.get_run_detail(db, pair["ai_run_id"])
        assert detail["metrics"]["ai_lift_pnl"] == pytest.approx(-.01175)
        assert detail["metrics"]["ai_cost_usd"] == pytest.approx(.01175)
        assert detail["trades"][0]["trading_costs"] > 0 and detail["trades"][0]["entry_id"]
        assert "_fills" not in detail["metrics"]


def test_news_never_uses_later_or_backdated_judgements(tmp_path):
    days = DAYS[:6]
    db = cached_db(tmp_path, {"AAA": daily(days)})
    with transaction(db) as conn:
        conn.execute("""INSERT INTO news_verdicts(symbol,as_of_utc,created_at,verdict,materiality,action,summary)
                        VALUES('AAA',?,?,'adverse','material','none','')""",
                     (str(days[0]) + "T18:00:00Z", str(days[1]) + "T15:00:00Z"))
    loaded = lab._load_news(db, ["AAA"], days[0], days[-1])
    assert lab._adverse(loaded, session_bounds(days[1])[0])[0] == {}
    assert set(lab._adverse(loaded, session_bounds(days[1])[1])[0]) == {"AAA"}
    assert lab._adverse(loaded, session_bounds(days[-1])[0])[0] == {}


def test_zero_budget_skip_is_not_an_approval():
    advisor = sim_lab_ai.CausalAIAdvisor(budget_usd=0)
    verdict, source = advisor.review_entry(as_of=session_bounds(DAYS[0])[1], symbol="AAA", playbook="ema",
                                           side="long", signal_strength=.83, features={})
    assert source == "budget_cap" and verdict.decision == "veto"


def test_review_text_fits_its_limit_and_new_instructions_are_asked_again(tmp_path, monkeypatch):
    # Seven percent of the reviews in the first paired replay were lost because their text did not end in time.
    allowed = sim_lab_ai.SimTradeVerdict.model_json_schema()["properties"]["rationale"]["maxLength"]
    assert int(re.search(r"under (\d+) characters", sim_lab_ai.REVIEW_INSTRUCTIONS)[1]) < allowed
    advisor = sim_lab_ai.CausalAIAdvisor(db_path=cached_db(tmp_path, {}), mock_fn=lambda task, facts: {"decision": "approve"})
    def source():
        return advisor.review_entry(as_of=session_bounds(DAYS[0])[1], symbol="AAA", playbook="ema", side="long",
                                    signal_strength=.83, features={})[1]
    assert [source(), source()] == ["mock", "cache:mock"]
    monkeypatch.setattr(sim_lab_ai, "REVIEW_INSTRUCTIONS", "Another wording.")
    assert source() == "mock"


def test_authorized_private_action_source_and_daily_trials(tmp_path, monkeypatch):
    days = DAYS[:6]
    db = cached_db(tmp_path, {s: daily(days) for s in ("AAPL", "SPY", "XLK", "SGOV", "SHY")})
    seen = []
    def actions(path, symbols, start, end, *, profile_id, interval):
        assert path == db and profile_id == PROFILE and interval == "1d"
        assert set(symbols) == {"AAPL", "SPY", "XLK", "SGOV", "SHY"}
        assert (start, end) == (str(lab._warmup_start(days[0], "1d")), str(days[-1]))
        return dict(events={}, errors=[])
    monkeypatch.setitem(sys.modules, "backend.corporate_actions", SimpleNamespace(load_actions=actions))
    scripted(monkeypatch, [], seen)
    info = lab.coverage(db)
    assert "continuous" in info["granularities"] and info["variants"] == ["control", "A", "B", "C", "D"]
    for trial in info["variants"]:
        req = payload(days, engine="multi_sleeve", symbols=["AAPL"], config={"variant": trial})
        exp = lab.start_experiment(db, **req, synchronous=True)
        assert exp["status"] == "completed", exp["error"]
        assert exp["runs"][0]["trial"] == trial and exp["runs"][0]["benchmark"]["sessions"] == 6
        assert PROFILE not in json.dumps(exp["config"])
        assert set(seen[-1][1]) == {"AAPL", "SPY", "XLK", "SGOV", "SHY"}
        if trial != "control":
            assert seen[-1][2]["entry_symbols"] == {"AAPL"}
    for key in ("profile_id", "interval", "_news", "events", "actions"):
        with pytest.raises(lab.SimLabError):
            lab.start_experiment(db, **payload(days, config={key: "fake"}), synchronous=True)
    with pytest.raises(lab.SimLabError):
        lab.start_experiment(db, **payload(days, config={"variant": "D"}), synchronous=True)


def test_auto_exit_follows_held_strategy_and_fills_next_open(monkeypatch):
    data = {"SPY": daily(DAYS[:35]), "AAA": daily(DAYS[:35])}
    data["AAA"][32] = bar(DAYS[32], 103.)
    def evaluate(spec, hist):
        entry = "macd" in str(spec).lower()
        return dict(signal=-1 if entry and len(hist) >= 32 else 1,
                    confidence=.9 if entry and len(hist) < 32 else .5)
    monkeypatch.setattr(lab.signal_core.indicators, "evaluate_strategy", evaluate)
    result = run(data, ["AAA"], days=DAYS[30:35], engine="auto_select",
                 cfg={"auto_strategies": ["ema", "macd"], "cooldown_bars": 3})
    assert len(result["trades"]) == 1
    trade = result["trades"][0]
    assert trade["playbook"] == "macd" and trade["exit_reason"] == "signal_reversal"
    assert trade["exit_time"] == lab.news_store.cutoff(session_bounds(DAYS[32])[0])
    assert trade["exit_price"] > 102
    assert result["metrics"]["entry_skips"]["cooldown"] >= 1


def intraday(day, count=26):
    bars = []
    for i in range(count):
        at = session_bounds(day)[0] + timedelta(minutes=15 * i)
        b = bar(day)
        b.update(timestamp=at.isoformat(), ts_ms=int(at.timestamp() * 1000))
        bars.append(b)
    return bars


@pytest.mark.parametrize("exit_name", ["regime_exit", "event_flatten"])
def test_intraday_profile_inputs_are_current_and_causal(monkeypatch, exit_name):
    bars = intraday(DAYS[0]) + intraday(DAYS[1])
    bars[27].update(high=100.9)
    seen = []
    actual = lab.exits.step
    def observe(profile, state, candle, context):
        seen.append(dict(context))
        return actual(profile, state, candle, context)
    monkeypatch.setattr(lab.exits, "step", observe)
    monkeypatch.setattr(lab.signal_core.indicators, "evaluate_strategy", lambda *a: dict(signal=1, confidence=.7))
    monkeypatch.setattr(lab.signal_core, "exit_regime", lambda hist, ts: "range")
    _, close = lab.session_bounds(DAYS[1])
    event = dict(symbol="AAA", start=lab.session_bounds(DAYS[1])[0] + timedelta(minutes=30), end=close)
    monkeypatch.setattr(lab.exits, "load_event_calendar", lambda: [event] if exit_name == "event_flatten" else [])
    result = lab.simulate_window({"AAA": bars, "SPY": bars}, symbols=["AAA"], engine="single_strategy",
                                 interval="15m", start_date=DAYS[1], end_date=DAYS[1])
    assert [t["exit_reason"] for t in result["trades"][:2]] == ["scale_out", exit_name]
    assert result["trades"][0]["entry_id"] == result["trades"][1]["entry_id"]
    assert seen[0]["atr"] == pytest.approx(lab.atr_series(bars[:27], 14)[-1])
    assert seen[0]["regime_ok"] is False
    assert seen[0]["event"] == ("flatten" if exit_name == "event_flatten" else "none")


def test_intraday_gap_expires_instead_of_filling_stale_entry(monkeypatch):
    bars = intraday(DAYS[0]) + intraday(DAYS[1])
    bars.pop(27)
    monkeypatch.setattr(lab.signal_core.indicators, "evaluate_strategy",
                        lambda spec, hist: dict(signal=int(len(hist) == 27), confidence=.7))
    result = lab.simulate_window({"AAA": bars, "SPY": bars}, symbols=["AAA"], engine="single_strategy",
                                 interval="15m", start_date=DAYS[1], end_date=DAYS[1])
    assert not result["trades"] and result["metrics"]["entry_skips"]["expired"] == 1


def test_warmup_splits_adjust_prior_prices_only_and_missing_references_block(monkeypatch):
    seen = []
    scripted(monkeypatch, [], seen)
    actions = {"events": {str(DAYS[14]): {"NVDA": dict(split=2., cash=4., pay_date=str(DAYS[41]))}}, "errors": []}
    data = {"NVDA": daily(DAYS[:14], 100.) + daily(DAYS[14:45], 50.), "SPY": daily(DAYS[:45])}
    data["SPY"].pop(12)
    result = run(data, ["NVDA"], days=DAYS[40:45], actions=actions)
    assert {b["close"] for b in seen[0][1]["NVDA"]} == {50.}
    assert result["metrics"]["dividend_income"] == result["metrics"]["dividend_receivable"] == 0.
    assert result["metrics"]["missing_by_symbol"] == {"XLK": 5, "SGOV": 5, "SHY": 5}
    gaps = result["metrics"]["warmup_missing_by_symbol"]
    assert gaps["SPY"] == gaps["NVDA"] + 1 and gaps["XLK"] == 280
    assert not result["metrics"]["benchmark"]["checks"]["coverage"]


def test_ai_unavailable_is_a_skip_without_paired_lift(monkeypatch, tmp_path):
    db = cached_db(tmp_path, {s: daily(DAYS[:35]) for s in ("AAA", "SPY")})
    monkeypatch.setattr(lab.signal_core.indicators, "evaluate_strategy", lambda *a: dict(signal=1, confidence=.71))
    exp = lab.start_experiment(db, **payload(DAYS[30:35], ai_mode="paired_ab", ai_budget_usd=0), synchronous=True)
    assert exp["status"] == "completed", exp["error"]
    ai = next(r for r in exp["runs"] if r["ai_enabled"])
    m = lab.get_run_detail(db, ai["id"])["metrics"]
    assert m["ai_vetoes"] == 0 and m["entry_skips"]["ai_unavailable"] > 0
    assert not m["ai_coverage_complete"] and m["ai_lift_pnl"] is None
    pairs = exp["summary"]["paired_ai"]
    assert pairs["avg_lift_pnl"] is None and not pairs["complete"] and pairs["matched_runs"] == 0


def test_cached_model_cost_keeps_after_cost_equity_and_lift_identical(monkeypatch, tmp_path):
    db = cached_db(tmp_path, {s: daily(DAYS[:35]) for s in ("AAA", "SPY")})
    monkeypatch.setattr(lab.signal_core.indicators, "evaluate_strategy", lambda *a: dict(signal=1, confidence=.71))
    async def answer(task, **kwargs):
        out = (sim_lab_ai.SimStrategyTriage() if task == "sim_strategy_check"
               else sim_lab_ai.SimTradeVerdict(decision="approve"))
        return SimpleNamespace(output=out, provider="mock", model="mock", est_cost_usd=.01)
    monkeypatch.setattr(sim_lab_ai.ai_router, "ask_json", answer)
    def simulate(budget):
        exp = lab.start_experiment(db, **payload(DAYS[30:35], ai_mode="paired_ab", ai_budget_usd=budget),
                                   synchronous=True)
        assert exp["status"] == "completed", exp["error"]
        ai = next(r for r in exp["runs"] if r["ai_enabled"])
        return exp, ai, lab.get_run_detail(db, ai["id"])
    cold, a, first = simulate(1.)
    warm, b, second = simulate(0.)
    assert cold["ai_spent_usd"] == .02 and warm["ai_spent_usd"] == 0
    assert a["ai_cost_usd"] == b["ai_cost_usd"] == .02 and a["ai_lift_pnl"] == b["ai_lift_pnl"] == -.02
    assert a["ai_spent_usd"] == .02 and b["ai_spent_usd"] == 0.
    assert first["curve"] == second["curve"]


def test_timeout_attempt_keeps_reservation_and_failed_experiment_saves_spend(monkeypatch, tmp_path):
    db = cached_db(tmp_path, {s: daily(DAYS[:35]) for s in ("AAA", "SPY")})
    monkeypatch.setattr(lab.signal_core.indicators, "evaluate_strategy", lambda *a: dict(signal=1, confidence=.71))
    calls = []
    async def fail(task, **kwargs):
        calls.append(task)
        raise TimeoutError
    def fail_save(*args):
        raise RuntimeError("fixture failed after simulated consumption")
    monkeypatch.setattr(sim_lab_ai.ai_router, "ask_json", fail)
    monkeypatch.setattr(sim_lab_ai.ai_router, "conservative_attempt_cost", lambda *a, **kw: .01)
    monkeypatch.setattr(lab, "_save_run", fail_save)
    exp = lab.start_experiment(db, **payload(DAYS[30:35], ai_mode="ai", ai_budget_usd=.01), synchronous=True)
    assert exp["status"] == "failed" and exp["ai_spent_usd"] == .01
    assert calls == ["sim_strategy_check"]


def test_slot_is_reserved_before_insertion_and_recovery_excludes_active(tmp_path, monkeypatch):
    db = cached_db(tmp_path, {"AAA": daily(DAYS[:3])})
    monkeypatch.setattr(lab, "_active_threads", {})
    monkeypatch.setattr(lab, "_cancel_events", {})
    monkeypatch.setattr(lab.threading.Thread, "start", lambda self: None)
    for _ in range(lab.MAX_ACTIVE_EXPERIMENTS):
        lab.start_experiment(db, **payload(DAYS[:3]))
    with pytest.raises(lab.SimLabError):
        lab.start_experiment(db, **payload(DAYS[:3]))
    assert len(lab.list_experiments(db, PROFILE)) == lab.MAX_ACTIVE_EXPERIMENTS
    assert lab.recover_orphans(db) == 0
    lab._active_threads.clear()
    assert lab.recover_orphans(db) == lab.MAX_ACTIVE_EXPERIMENTS
    assert all(e["status"] == "failed" for e in lab.list_experiments(db, PROFILE))
    def bad_start(self):
        raise RuntimeError("cannot launch")
    monkeypatch.setattr(lab.threading.Thread, "start", bad_start)
    with pytest.raises(RuntimeError, match="cannot launch"):
        lab.start_experiment(db, **payload(DAYS[:3]))
    assert not lab._active_threads
    assert all(e["status"] == "failed" for e in lab.list_experiments(db, PROFILE))


def test_option_decay_and_last_tradable_expiry():
    opened, closed = session_bounds(date(2024, 3, 26))
    order = dict(direction=1)
    contract, mid, _ = lab._option_order(order, 100., opened, [], {"option_dte": 4}, "15m", "intraday", 1.)
    # Mar 30 was a Saturday and Mar 29 was Good Friday.
    assert contract["expiry_at"] == session_bounds(date(2024, 3, 28))[1]
    assert contract["time_cutoff"].date() == date(2024, 3, 27)
    assert lab._option_mark(contract, 100., closed) < mid
    with pytest.raises(lab.SimLabError, match="expired option"):
        lab._option_mark(contract, 100., session_bounds(date(2024, 4, 1))[0])
    assert lab._option_order(order, 100., session_bounds(date(2024, 3, 28))[0], [], {"option_dte": 2},
                             "15m", "intraday", 1.) is None
    with pytest.raises(lab.SimLabError):
        lab._validate_config({"option_dte": 1}, "options_sim", "1d")


def test_alpha_is_unavailable_if_a_reset_window_is_unmatched():
    rows = [dict(variant="baseline", start_date=str(day), end_date=str(day), net_pnl=1., return_pct=.01,
                 alpha_pct=alpha, max_drawdown_pct=0., total_trades=0, trimmed_trades=0, ai_vetoes=0)
            for day, alpha in zip(DAYS[:2], [1., None])]
    summary = lab._summarize_experiment(rows)["variants"]["baseline"]
    assert summary["alpha_runs"] == 1 and summary["avg_alpha_pct"] is None


def test_worker_slice_preserves_warmup_but_excludes_future():
    series = daily(DAYS[:455])
    store = lab.CausalBarStore({"SPY": series})
    trimmed = store.window(DAYS[400], DAYS[410], "1d")
    assert trimmed["SPY"] == series[120:411]


def test_missing_delayed_bar_expires_even_if_every_symbol_is_absent(monkeypatch):
    days = DAYS[:6]
    data = {sym: daily(days[:2] + days[3:]) for sym in ("AAA", "SPY")}
    scripted(monkeypatch, [dict(entries=[buy()])])
    result = run(data, ["AAA"], cfg={"delay_bars": 1})
    assert not result["trades"]
    assert result["metrics"]["entry_skips"]["expired"] == 1


def held(sym, price, stop, *, high=None, playbook="momentum", profile=None, qty=10):
    profile = profile or lab.multi_sleeve.sleeve_profile(playbook, lab.multi_sleeve.resolve_config())
    state = lab.exits.ExitState("long", price, qty, qty, price - stop, stop, high or price)
    return dict(symbol=sym, playbook=playbook, instrument="stock", multiplier=1, profile=profile, state=state,
                entry_time="2026-01-02T14:30:00Z", entry_id=sym, entry_spread=.01, entry_slip=.02, dividend=0.,
                low_water=price, atr=1., strength=1., regime="risk_on", direction=1, ai_verdict=None, ai_reason=None)


def test_stop_at_the_open_comes_before_a_core_purchase(monkeypatch):
    days = DAYS[:6]
    data = {"SPY": daily(days), "AAA": daily(days)}
    data["SPY"][3] = bar(days[3], 96., low=90.)       # opens below the first lot's stop at about 97
    core = buy("SPY", qty=10, distance=3., sleeve="spy_core")
    scripted(monkeypatch, [dict(entries=[core]), {}, dict(entries=[core])])
    result = run(data, ["AAA"], cfg={"variant": "B"})
    trade, = result["trades"]
    assert (trade["quantity"], trade["exit_reason"]) == (10, "stop_loss")
    assert trade["exit_time"] == lab.news_store.cutoff(session_bounds(days[3])[0])
    assert 95.9 < trade["exit_price"] < 96 and trade["mae_r"] < 1.5      # not measured against the later low of 90
    assert result["metrics"]["entry_skips"] == {"stopped_at_open": 1}


@pytest.mark.parametrize("variant,filled", [("control", True), ("A", False)])
def test_active_entry_never_fills_more_than_one_atr_above_its_signal(monkeypatch, variant, filled):
    data = {s: daily(DAYS[:6]) for s in ("AAA", "SPY")}
    data["AAA"][1] = bar(DAYS[1], 101.2)
    config = lab.multi_sleeve.resolve_config()
    scripted(monkeypatch, [dict(entries=[buy(distance=config.momentum_stop_atr)])])     # ATR 1
    result = run(data, ["AAA"], cfg={"variant": variant})
    assert bool(result["trades"]) == filled
    assert result["metrics"]["entry_skips"] == ({} if filled else {"limit_price": 1})


def test_fill_repeats_the_capacity_check_of_the_forward_comparison(monkeypatch):
    days = DAYS[:6]
    data = {s: daily(days) for s in ("AAA", "BBB", "CCC", "SPY")}
    data["AAA"][1] = bar(days[1], 100.4)              # a small gap up must not drop a share
    regime = dict(label="cautious", scalar=.5)
    scripted(monkeypatch, [dict(macro_regime=regime, entries=[
        buy("AAA", target_weight=.08), buy("BBB", target_weight=.08), buy("CCC", target_weight=.08)])])
    calls = []
    def capacity(symbol, sleeve, price, distance, **facts):
        calls.append((symbol, price, facts))
        return {"AAA": (99, None), "BBB": (7, None), "CCC": (0, "cluster_limit")}[symbol]
    monkeypatch.setattr(lab.multi_sleeve, "entry_capacity", capacity)
    result = run(data, ["AAA", "BBB", "CCC"], cfg={"variant": "C"})
    assert {t["symbol"]: t["quantity"] for t in result["trades"]} == {"AAA": 20, "BBB": 7}
    assert result["metrics"]["entry_skips"] == {"cluster_limit": 1}
    opened = int(session_bounds(days[1])[0].timestamp() * 1000)
    for symbol, price, facts in calls:
        assert facts["macro"] == regime and facts["variant"] == "C" and facts["one_way"] > 0
        assert price == pytest.approx(data[symbol][1]["open"] + facts["one_way"])
        assert max(b["ts_ms"] for series in facts["history"].values() for b in series) < opened
    assert calls[2][2]["positions"]["BBB"]["mark"] == 100 and calls[2][2]["cash"] < calls[0][2]["cash"] == 25_000


def test_new_core_lot_keeps_its_own_high_since_entry():
    book = lab.LabBook(25_000., {}, 1.)
    old, new = held("SPY", 100., 109., high=115., playbook="spy_core"), held("SPY", 110., 107.25, playbook="spy_core")
    old["state"] = replace(old["state"], stop_reason="trailing_stop", breakeven_done=True)
    book.lots["SPY"] = [old, new]
    book.sync_core("SPY")
    assert [lot["state"].high_water for lot in book.lots["SPY"]] == [115., 110.]
    for lot in book.lots["SPY"]:
        assert (lot["state"].stop, lot["state"].stop_reason, lot["state"].breakeven_done) == (109., "trailing_stop", True)


def test_core_addition_risks_only_the_distance_to_the_shared_stop():
    book = lab.LabBook(25_000., lab.costs.resolve_profiles(["SPY"]), 1.)
    book.lots["SPY"] = [held("SPY", 500., 460., playbook="spy_core", qty=5)]
    order = dict(symbol="SPY", playbook="spy_core", profile=book.lots["SPY"][0]["profile"], stop_distance=40., atr=1.,
                 quantity=9, strength=1., direction=1, risk_pct=1., max_position_pct=1.)
    # An open risk of 125 dollars leaves 110 for this purchase, enough for four shares at 25.14 each.
    book.buy(order, "2026-01-05T14:30:00Z", 485., .02, .05, lambda lot: 485., max_stop_risk=235 / 27_425, friction_gate=True)
    old, new = (lot["state"] for lot in book.lots["SPY"])
    assert (new.quantity, new.stop, old.stop) == (4, pytest.approx(460.), 460.)
    assert new.initial_risk_per_unit == pytest.approx(25.07) and old.initial_risk_per_unit == 40.


@pytest.mark.parametrize("cfg,blocked", [({}, False), ({"daily_loss_limit": .08}, True)])
def test_multi_sleeve_has_no_daily_limit_unless_set(monkeypatch, cfg, blocked):
    days, names = DAYS[:6], ["AAA", "BBB", "CCC", "DDD", "EEE"]
    data = {s: daily(days) for s in ("FFF", "SPY")} | {s: daily(days[:2]) + daily(days[2:], 88.) for s in names}
    scripted(monkeypatch, [dict(entries=[buy(s, 50, 1.5) for s in names]), dict(entries=[buy("FFF")])])
    result = run(data, [*names, "FFF"], cfg=cfg)              # all five gap through their stops, a loss above 8%
    assert result["metrics"]["entry_skips"].get("daily_loss", 0) == blocked
    assert ("FFF" in {t["symbol"] for t in result["trades"]}) != blocked


def test_multi_sleeve_stops_use_the_current_atr_and_both_trading_costs(monkeypatch):
    days = DAYS[30:36]
    data = {s: daily(DAYS[:36]) for s in ("AAA", "SPY")}
    data["AAA"][32].update(high=101., low=99.2)
    seen = []
    actual = lab.exits.step
    def observe(profile, state, candle, context):
        seen.append((candle["ts_ms"], state.entry_price, dict(context)))
        return actual(profile, state, candle, context)
    monkeypatch.setattr(lab.exits, "step", observe)
    scripted(monkeypatch, [dict(entries=[buy()])])
    run(data, ["AAA"], days=days)
    atr = lab.atr_series(data["AAA"], 14, live_rules=True)
    assert [c["atr"] for _, _, c in seen] == pytest.approx(atr[31:])
    assert seen[1][2]["atr"] > seen[0][2]["atr"]
    assert all(c["cost_allowance_per_unit"] == pytest.approx(2 * (entry - 100)) for _, entry, c in seen)


@pytest.mark.parametrize("direction,known,event", [
    (1, "2026-12-30T15:00:00Z", "tighten"), (1, "2026-12-30T14:00:00Z", "none"), (-1, "2026-12-30T15:00:00Z", "none")])
def test_only_news_after_entry_tightens_and_never_a_put(direction, known, event):
    selector = SimpleNamespace(exit_inputs=lambda lot, hist: {})
    lot = held("AAA", 100., 97.) | dict(direction=direction, entry_time="2026-12-30T14:30:00Z",
                                       profile=lab.exits.default_profile("swing"))
    context = lab._exit_context(selector, lot, [], session_bounds(date(2026, 12, 30))[1],
                                {"AAA": dict(as_of_utc=known, verdict="adverse")}, set(), [])
    assert context["event"] == event
