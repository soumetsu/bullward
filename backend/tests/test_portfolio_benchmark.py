import pytest
from backend import benchmark as b


def test_only_prior_holders_get_cash_and_split_once():
    book = b.SpyLedger(1000, 100)
    assert book.mark("2025-01-02", 100, dividend=2, split=2) == (1000, 1000)
    assert book.mark("2025-01-03", 49, dividend=1, split=2, final=False) == (1000, 980)
    assert book.mark("2025-01-03", 50, dividend=1, split=2) == pytest.approx((1020, 1000), abs=1e-10)
    assert book.mark("2025-01-06", 55)[0] == pytest.approx(1122)
    with pytest.raises(ValueError):
        book.mark("2025-01-06", 56)


def series():
    days = [day for y in range(2020, 2025) for day in b._year_sessions(y)]
    return [dict(date=str(d), equity=100 * 1.12 ** (i / len(days) * 5),
                 spy_equity=100 * 1.10 ** (i / len(days) * 5), spy_price_equity=100) for i,d in enumerate(days, 1)]


def test_require_five_years_and_independent_versioned_forward_evidence():
    rows = series()
    historical = b.report(rows, 100)
    assert historical["rolling_count"] == 25 and historical["rolling_win_pct"] == 100
    assert historical["status"] == "meets_targets"
    assert historical["spy_price_return_pct"] == 0
    assert historical["excess_cagr_pp"] == pytest.approx(2, abs=.01)
    assert historical["tax_scenario"]["portfolio"]["after_tax"] == pytest.approx((rows[-1]["equity"] - 100) * .65)
    for n in (20, 125, 126):
        forward = b.report(rows[:n], 100, forward=True)
        result = b.review(historical, forward, strategy_checks={"existing": True}, matched_version=True)
        assert result["ready_for_human_review"] == (n >= 126)
        assert not result["automatic_promotion"] and not result["long_term_forward_verified"]
    for checks, version in [({}, True), ({"pf": False}, True), ({"pf":True}, False)]:
        assert not b.review(historical, forward, strategy_checks=checks, matched_version=version)["ready_for_human_review"]
    assert not b.review(historical, historical, strategy_checks={"ok": True}, matched_version=True)["ready_for_human_review"]


def test_no_shortening_or_assuming_coverage():
    rows = series()
    assert b.report(rows[1:], 100)["status"] == "insufficient_data"
    assert b.report(rows, 100, coverage_errors=["dividends missing"])["status"] == "insufficient_data"
    assert b.report(rows[:5]+rows[6:], 100)["status"] == "insufficient_data"
    assert b.report([dict(rows[0], spy_equity=None)], 100)["blockers"]
    with pytest.raises(ValueError):
        b.report(rows[:3]*2, 100)
    rows[5]["equity"] = 78
    assert b.report(rows, 100)["status"] == "below_targets"
    rows[5]["equity"] = 99
    assert not b.report(rows, 100)["checks"]["drawdown"]


def test_fixed_search_and_untrusted_clients_cannot_publish(tmp_path, monkeypatch):
    from backend import database, main, spy_research as research
    from fastapi.testclient import TestClient
    from backend.paper import transaction
    path = tmp_path / 'research.sqlite3'
    database.migrate_database(path)
    profile = "00000000-0000-4000-8000-000000000001"
    batch = research.freeze(path, profile, "2026-12-29")
    with transaction(path) as c:
        assert c.execute("SELECT count(*) FROM spy_trials WHERE batch=?", (batch,)).fetchone()[0] == 35
    assert research.historical(path,profile) == []
    monkeypatch.setenv('INVEST_OBSERVATIONS_DB',str(path))
    monkeypatch.setenv('INVEST_LIVE_FEED','0')
    with TestClient(main.app) as client:
        url = '/api/spy/overview?profile_id='+profile
        assert client.get(url).json()['automatic_promotion'] is False
        assert client.get(url, headers={'X-Bullward-Environment':'live'}).status_code in (403,409)
        assert client.get(url[:-1]+'2').status_code == 404
        assert client.post(url,json={'ready_for_human_review':True}).status_code == 405


def test_experiment_list_keeps_own_runs_within_reach_of_the_limit(tmp_path, monkeypatch):
    from backend import database, main, spy_research as research
    from fastapi.testclient import TestClient
    from backend.paper import transaction
    path = tmp_path / "research.sqlite3"
    database.migrate_database(path)
    profile = "00000000-0000-4000-8000-000000000001"
    batch = research.freeze(path, profile, "2026-12-29")
    with transaction(path) as c:
        trial, = c.execute("SELECT id FROM spy_trials WHERE batch=? LIMIT 1", (batch,)).fetchone()
        for day, name in enumerate(("own", "frozen", "interrupted"), 1):
            c.execute("""INSERT INTO sim_experiments (id,profile_id,name,mode,granularity,interval,config_json,status,created_at)
                         VALUES (?,?,?,'multi_sleeve','multi_day','1d','{}','completed',?)""", (name, profile, name, f"2026-12-0{day}"))
            c.execute("""INSERT INTO sim_runs (id,experiment_id,variant,start_date,end_date,symbols_json,starting_equity,
                         ending_equity,net_pnl,return_pct,metrics_json,curve_json)
                         VALUES (?,?,'v','2026-12-01','2026-12-02','[]',1,1,0,0,'{}','[]')""", ("run-" + name, name))
        c.execute("UPDATE spy_trials SET run_id='run-frozen' WHERE id=?", (trial,))
    monkeypatch.setenv("INVEST_OBSERVATIONS_DB", str(path))
    monkeypatch.setenv("INVEST_LIVE_FEED", "0")
    with TestClient(main.app) as client:
        shown = client.get(f"/api/sim-lab/experiments?limit=2&profile_id={profile}").json()["experiments"]
        assert [item["name"] for item in shown] == ["interrupted", "own"]
        assert client.get("/api/sim-lab/experiments/frozen").json()["name"] == "frozen"


def test_portfolio_screen_keeps_scorecard_floor_and_search_hurdle():
    from backend import spy_research, scorecard
    weaker = scorecard.GateConfig(min_profit_factor=1.0, max_drawdown_pct=40)
    m = dict(net=600,pf=1.29,trades=102,costs=15,drawdown=11,testing={'t_stat':2.0},
             benchmark={'annual':[{'return_pct':10}]*5,'return_pct':10,'risk_matched_return_pct':6})
    result = spy_research.strategy_checks(m,weaker,.35,100)
    assert not result['max_drawdown'] and not result['profit_factor'] and not result['multiple_testing']


def test_historical_guard_and_strictly_past_freeze(tmp_path):
    from backend import spy_research as research
    with pytest.raises(ValueError):
        research.freeze(tmp_path / "absent", "owner", "2099-12-30")
    for _, variant, spec in research.matrix("2026-12-29"):
        assert spec["config"]["max_position_pct"] == (.60 if variant == "D" else .20)


def test_frozen_review_integrates_all_scenarios(monkeypatch):
    from backend import spy_research as research
    hist = b.report(series(), 100)
    results = [dict(scenario=case,variant=variant,current_code=True,matched_inputs=True,frozen_at="2025-01-02",
                    benchmark=hist,checks={"existing":True},net=35)
               for case,variant,_ in research.matrix("2025-01-01")]
    row = dict(variant="C",benchmark=b.report(series()[:126],100,forward=True),passed_arena=True)
    arena = dict(books=[row],started_at="2025-01-03",current_code=True)
    monkeypatch.setattr(research, "historical", lambda *a: results)
    monkeypatch.setattr(research, "forward_report", lambda *a: arena)
    def ready():
        return research.overview(None, None)["arena"]["books"][0]["review"]["ready_for_human_review"]
    assert ready()
    row["benchmark"]["sessions"] += 1
    assert not ready()
    row["benchmark"]["sessions"] = 189
    assert ready()
    results[0]["matched_inputs"] = False
    assert not ready()
    results[0]["matched_inputs"] = True
    assert ready()
    # A gap in any scenario of this variant blocks the review, also in the ones without a return hurdle.
    index = next(i for i, r in enumerate(results) if (r["scenario"], r["variant"]) == ("without_metals", "C"))
    results[index] = dict(results[index], benchmark=dict(hist, blockers=["Missing dividend history."]))
    assert not ready()
    results[index] = dict(results[index], benchmark=hist)
    assert ready()
    results.pop()
    assert not ready()


@pytest.mark.parametrize("synced,matched", [(None, True), ("after_end", True), ("between", False), ("during", False)])
def test_whole_batch_must_read_one_state_of_the_stored_data(tmp_path, monkeypatch, synced, matched):
    """A dividend sync during the first Prompt 101 batch moved one arm by several points."""
    import json
    from datetime import datetime
    from backend import database, spy_research as research
    from backend.paper import transaction
    from backend.timeframes import session_bounds
    path, profile = tmp_path / "db", "00000000-0000-4000-8000-000000000001"
    database.migrate_database(path)
    def candle(day, close):
        at = int(session_bounds(datetime.fromisoformat(day).date())[0].timestamp() * 1000)
        with transaction(path) as c:
            c.execute("""INSERT OR REPLACE INTO history_bars (symbol,interval,ts_ms,source,open,high,low,close,volume,
                         session,adjusted,fetched_at_ms) VALUES ('SPY','1d',?,'schwab',1,2,.5,?,1,'regular',1,1)""", (at, close))
    candle("2026-12-28", 1.)
    done = []
    def replay(db_path, *, name, **spec):
        done.append(name)
        if synced == "after_end" and len(done) == 12:
            candle("2026-12-29", 1.5)             # today's candle, which no trial uses
        if synced == "during" and len(done) == 35:
            candle("2026-12-28", 1.5)             # no later trial could notice this one
        key = f"run{len(done)}"
        with transaction(path) as c:
            c.execute("""INSERT INTO sim_experiments (id,profile_id,name,mode,granularity,interval,config_json,status,
                         created_at) VALUES (?,?,?,'multi_sleeve','walk_forward','1d','{}','completed','x')""", (key, profile, name))
            c.execute("""INSERT INTO sim_runs (id,experiment_id,variant,start_date,end_date,symbols_json,starting_equity,
                         ending_equity,net_pnl,return_pct,metrics_json,curve_json) VALUES (?,?,'v','a','b','[]',1,1,0,0,?,'[]')""",
                      (key, key, json.dumps(dict(net_pnl=6, profit_factor=2, total_trades=9, total_costs=1,
                                                 max_drawdown_pct=3, benchmark=dict(return_pct=10, blockers=[])))))
        return dict(id=key, status="completed", runs=[dict(id=key)])
    monkeypatch.setattr(research.sim_lab, "start_experiment", replay)
    batch = research.freeze(path, profile, "2026-12-28")
    with research.sim_lab._reader(path) as c:
        trials = [r[0] for r in c.execute("SELECT id FROM spy_trials WHERE batch=? ORDER BY rowid", (batch,))]
    for number, trial in enumerate(trials):
        if synced == "between" and number == 30:
            candle("2026-12-28", 1.5)             # before the last scenario only
        research.run_trial(path, trial)
    rows = research.historical(path, profile)
    assert len(rows) == 35 and {r["matched_inputs"] for r in rows} == {matched}
    assert all(bool(r["benchmark"]["blockers"]) != matched for r in rows)
    assert research.overview(path, profile)["complete"] is matched
    # Resuming an older batch must not report on a newer one.
    research.freeze(path, profile, "2026-12-28")
    assert research.historical(path, profile) == []
    assert len(research.historical(path, profile, batch)) == 35


def test_stored_data_includes_the_action_warnings_of_every_window(tmp_path, monkeypatch):
    from datetime import date
    from backend import database, spy_research as research
    path, seen, old_basis = tmp_path / "db", set(), True
    database.migrate_database(path)
    def load(db_path, symbols, start, end, **kwargs):
        seen.add((start, end))
        # Older candles keep the longer window on the old share basis, whatever a sync repairs later.
        return dict(events={}, errors=["Old share basis."] if start.year < 2018 or old_basis else [])
    monkeypatch.setattr(research.sim_lab, "_load_actions", load)
    before = research.stored_data(path, "owner", "2026-12-28")
    assert research.stored_data(path, "owner", "2026-12-28") == before
    old_basis = False
    assert research.stored_data(path, "owner", "2026-12-28") != before
    assert seen == {(research.sim_lab._warmup_start(date.fromisoformat(spec["start_date"]), "1d"),
                     date.fromisoformat(spec["end_date"])) for _, _, spec in research.matrix("2026-12-28")}


def test_register_one_profile_only(tmp_path):
    from backend import database, spy_research as research
    path = tmp_path / "db"
    database.migrate_database(path)
    owner = '00000000-0000-4000-8000-000000000001'
    eid = research.launch_forward(path, owner)
    assert research.launch_forward(path, owner) == eid
    data = research.overview(path, owner)
    assert data["arena"]["attempts"] == 1
    assert [x["variant"] for x in data["arena"]["books"]] == ["control", "A", "B", "C"]
    assert not any(x["review"]["ready_for_human_review"] for x in data["arena"]["books"])
    assert research.forward_report(path, "other") == {}
    assert data["arena"]["limitation"] is None
    with research.transaction(path) as c:
        c.execute("UPDATE arena_comparisons SET progress_json=json_set(progress_json,'$.undated',json('[\"AAPL\"]'))")
    found = research.forward_report(path, owner)
    assert found["limitation"].startswith("Earnings dates missing for 1 stock(s).") and found["detail"] is None


def test_replay_window_cache_does_not_bypass_cutoff_or_mix_bars():
    from backend import multi_sleeve as ms
    from datetime import datetime, UTC
    cache = {}
    raw = [dict(timestamp=datetime(2022, 1, d, tzinfo=UTC), close=d) for d in [5, 3, 4]]
    for day in (5, 3, 4):
        cutoff = datetime(2022, 1, day, tzinfo=UTC)
        assert ms._history(ms.ReplayWindow(raw, cache), cutoff) == ms._history(raw, cutoff)
    updated = [dict(raw[1], close=45)]
    assert ms._history(ms.ReplayWindow(updated, cache), cutoff)[0]['close'] == 45


def test_core_additions_ratchet_all_stops_without_changing_entry_costs():
    from backend import multi_sleeve as ms, exits
    from backend.sim_lab_book import LabBook
    book = LabBook(25_000, {}, 1)
    profile = ms.sleeve_profile("spy_core", ms.resolve_config("aggressive"))
    book.lots["SPY"] = [dict(playbook="spy_core", state=exits.open_state(profile, "long", price, 10, 1))
                        for price in [98, 102, 101]]
    tightest = max(lot["state"].stop for lot in book.lots["SPY"])
    book.sync_core("SPY")
    assert {lot["state"].stop for lot in book.lots["SPY"]} == {tightest}
    assert [lot["state"].entry_price for lot in book.lots["SPY"]] == [98, 102, 101]
