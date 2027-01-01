"""Offline Prompt 101 Active strategy, frozen Arena and HTTP boundary tests."""

from datetime import UTC, date, datetime, timedelta
import json
from types import SimpleNamespace

import pytest

from backend import arena_runner as runner, auth, multi_sleeve as ms, news_store, shadow_arena as arena, universe
from backend.tests.test_shadow_arena import account, http, quote
from backend.timeframes import session_bounds
from backend.workspace import DEFAULT_PROFILE_ID


DAY = date(2026, 11, 30)
OPEN, CLOSE = session_bounds(DAY)
SYMBOLS = universe.CURATED_SYMBOLS
NO_ACTIONS = {"events": {}, "errors": []}


def series(day=DAY, count=80, *, fresh=False, width=.5):
    dates = []
    while len(dates) < count:
        day = runner._previous(day)
        dates.append(day)
    result = []
    for i, day in enumerate(reversed(dates)):
        price = 100 - .06 * (count - 1 - i)
        if fresh and i == count - 2:
            price = 99.
        result.append(dict(timestamp=session_bounds(day)[0].isoformat(), interval="1d",
                           open=price, close=price, high=price + width, low=price - width))
    return result


def allocate(variant, *, data=None, **kwargs):
    return ms.evaluate_portfolio(kwargs.pop("at", OPEN), data or {"SPY": series()}, variant=variant,
                                 **({"equity": 25_000, "cash": 25_000} | kwargs))


def test_default_control_is_unchanged_and_history_only_cannot_be_enabled_by_overrides():
    values = {"SPY": series(), "AAPL": series(fresh=True)}
    expected = ms.evaluate_portfolio(OPEN, values, equity=25_000, cash=25_000)
    assert allocate("control", data=values, entry_state={}, peak_equity=1e6) == expected
    assert any(e["symbol"] == "SPY" for e in expected["entries"])
    for invalid in ("D", "other", "d"):
        with pytest.raises(ValueError):
            allocate(invalid, config=ms.resolve_config(overrides={"history_only": True}))
    with pytest.raises(ValueError):
        allocate("D", history_only="true")
    with pytest.raises(arena.ArenaError):
        arena.normalize_config({"overrides": {"variant": "D", "history_only": True}})


def test_fresh_momentum_reclaim_cooldown_and_no_repeated_high_chasing():
    assert allocate("A")["entries"] == []
    state = {}
    data = {"SPY": series(), "AAPL": series(fresh=True)}
    initial = allocate("A", entry_state=state, data=data)
    assert [e["symbol"] for e in initial["entries"]] == ["AAPL"]
    restored = json.loads(json.dumps(state))
    for days in range(4):
        result = allocate("A", entry_state=restored, data=data, at=OPEN + timedelta(days=days))
        assert any(s["reason"] == "cooldown" and s["symbol"] == "AAPL" for s in result["skipped"])
    assert not allocate("A", data=data, entry_symbols=["SPY"])["entries"]
    assert not allocate("A", data=data, adverse_news={"AAPL": {}})["entries"]
    # A huge new high is no reason to chase an extended move.
    data["AAPL"][-1].update(high=116, close=115)
    assert not allocate("A", data=data)["entries"]


def test_core_incremental_rebalance_no_duplicates_priority_and_caps(monkeypatch):
    state = {}
    first = allocate("B", entry_state=state)
    assert [(e["sleeve"], e["quantity"]) for e in first["entries"]] == [("spy_core", 50)]
    old = dict(entry_price=100., stop_price=97., quantity=10, sleeve=ms.CORE)
    assert not allocate("B", open_positions={"SPY": old}, entry_state=state, at=OPEN + timedelta(days=1))["entries"]
    top = allocate("C", open_positions={"SPY": old}, config=ms.resolve_config(overrides={"max_positions": 1}))
    assert top["entries"][0]["quantity"] == 40
    assert top["entries"][0]["stop_price"] >= old["stop_price"]
    assert not allocate("C", open_positions={"SPY": old}, working_buy_risk=2000)["entries"]
    assert allocate("D", history_only=True)["entries"][0]["quantity"] == 89  # stop risk binds before 60%
    assert allocate("D", history_only=True, data={"SPY": series(width=.2)})["entries"][0]["quantity"] == 150
    assert not ms.sleeve_profile(ms.CORE, ms.resolve_config()).scale_out
    full = {"SPY": dict(old, quantity=50)}
    monkeypatch.setattr(ms, "_macro", lambda _: dict(scalar=.5, label="cautious"))
    trim = allocate("B", entry_state=state, open_positions=full, at=OPEN + timedelta(days=2))
    assert [(item["quantity"], item["reason"]) for item in trim["exits"]] == [(25, "core_rebalance")]
    assert allocate("B", open_positions=full, adverse_news={"SPY": {}})["exits"][0]["reason"] == "adverse_news"
    stopped = {"SPY": dict(old, quantity=50, stop_price=100)}
    assert [e["reason"] for e in allocate("B", open_positions=stopped)["exits"]] == ["hard_stop"]
    monkeypatch.setattr(ms, "_macro", lambda _: dict(scalar=0, label="risk_off"))
    off = allocate("C", data={"SPY": series(), "SGOV": series()}, open_positions=full)
    assert off["exits"][0]["quantity"] == 50 and not off["entries"]
    assert off["defensive_allocation"]["symbol"] == "SGOV"


def test_risk_taper_uses_only_prior_peak_and_sizes_on_current_equity():
    cfg = ms.resolve_config("aggressive")
    assert ms.entry_risk_pct("C", cfg, 25_000) == .015
    assert ms.entry_risk_pct("C", cfg, 100_000) == .0075
    assert ms.entry_risk_pct("C", ms.resolve_config("conservative"), 1e6) == .005
    assert ms.entry_risk_pct("B", cfg, 1e6) == .015
    base = dict(config=cfg, peak_equity=100_000, equity=20_000, data={"SPY": series(width=2)})
    c = allocate("C", **base)["entries"][0]
    assert c["quantity"] == 13 and c["stop_risk_pct"] < .0075
    assert allocate("B", **base)["entries"][0]["quantity"] > c["quantity"]


def test_capacity_enforces_current_notional_vol_cluster_friction_and_top_up_risk():
    common = dict(variant="C", config=ms.resolve_config(), equity=25_000, cash=20_000,
                  peak_equity=25_000, history={s: series() for s in ("SPY", "QQQ", "IWM")},
                  macro={"label": "risk_on", "scalar": 1.})
    held = dict(quantity=10, mark=100., entry_price=100., stop_price=95., sleeve="momentum")
    def room(**changes):
        kwargs = common | {"positions": {}} | changes
        return ms.entry_capacity("SPY", ms.CORE, 100, 5, **kwargs)
    assert room(cash=150)[0] == 1
    assert room(one_way=.30)[1] == "friction"
    assert room(positions={"IWM": held, "QQQ": held})[1] == "cluster_limit"
    assert room(positions={"IWM": held}, config=ms.resolve_config(overrides={"max_positions": 1}))[1] == "slot_limit"
    assert room(positions={"SPY": dict(held, sleeve=ms.CORE, quantity=49)})[1] == "stop_risk_limit"
    assert room(working_buy_risk=1749)[0] == 0
    assert room(macro={"label": "risk_on", "scalar": .0001})[1] == "volatility_limit"


@pytest.mark.parametrize("count", range(2, 12))
def test_short_history_exposes_only_closed_daily_bars(count):
    data = series(DAY + timedelta(days=1), count=count)
    snap = arena._Snapshot(OPEN + timedelta(minutes=90), {"SPY": data}, {}, {}, {})
    assert snap.completed("SPY") == count - 1
    assert snap.inputs()["bars_by_symbol"]["SPY"] == data[:-1]
    assert snap.price("SPY") == data[-2]["close"]
    assert arena._Snapshot(CLOSE, {"SPY": data}, {}, {}, {}).completed("SPY") == count


@pytest.fixture
def comparison(temp_db, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=UTC):
            return (OPEN - timedelta(minutes=15)).astimezone(tz)
    monkeypatch.setattr(runner, "datetime", Clock)
    return runner.start_comparison(temp_db, DEFAULT_PROFILE_ID, SYMBOLS)


def advance(db, experiment, at, *, close=False, actions=NO_ACTIONS, price=100., news=None, events=None,
            quote_at=None, day=DAY):
    history = series(day + timedelta(days=1) if close else day)
    if close:
        history[-1].update(open=100., close=price, high=max(price, 101.), low=min(price, 99.))
    quotes = {} if close else {s: quote(price, quote_at or at) for s in SYMBOLS}
    return runner.advance(db, experiment, as_of=at, bars=dict.fromkeys(SYMBOLS, history), quotes=quotes,
                          events=events or {}, news=news or {}, news_fresh=True, actions=actions, closing=close)


def books(db, experiment):
    return {book.label: book for book in arena._load(db, experiment)[0]}


def test_frozen_identity_signal_next_eligible_quote_intraday_stop_and_restart(temp_db, comparison):
    assert runner.start_comparison(temp_db, DEFAULT_PROFILE_ID, reversed(SYMBOLS)) == comparison
    with pytest.raises(arena.ArenaError):
        runner.start_comparison(temp_db, DEFAULT_PROFILE_ID, SYMBOLS, 1000)
    with pytest.raises(arena.ArenaError):
        runner.start_comparison(temp_db, DEFAULT_PROFILE_ID, ["SPY"])
    assert advance(temp_db, comparison, OPEN)
    assert not advance(temp_db, comparison, OPEN)
    first = books(temp_db, comparison)
    assert set(first) == set(runner.VARIANTS)
    assert all(book.config["risk_level"] == "aggressive" for book in first.values())
    assert not any(b.positions for b in first.values()) and first["B"].waiting_entries
    assert advance(temp_db, comparison, OPEN + timedelta(seconds=1), quote_at=OPEN)
    assert not books(temp_db, comparison)["B"].positions
    assert advance(temp_db, comparison, OPEN + timedelta(seconds=30), price=110)
    filled = books(temp_db, comparison)
    assert filled["B"].positions["SPY"]["quantity"] == 45
    assert filled["B"].cash >= 0 and filled["A"].cash == 25_000.
    assert advance(temp_db, comparison, OPEN + timedelta(seconds=60), price=114)
    assert books(temp_db, comparison)["B"].closing_peak == 25_000.
    assert advance(temp_db, comparison, OPEN + timedelta(seconds=90), price=100)
    final = books(temp_db, comparison)
    assert not final["B"].positions and final["B"].closed_trades == 1 and final["B"].decisions == 1
    marks = arena.get_experiment(temp_db, comparison)["runs"]
    assert len({r["latest"]["snapshot_id"] for r in marks}) == 1
    assert arena.build_arena_report(temp_db, comparison)["champion"]["benchmark"]["sessions"] == 0
    with arena.transaction(temp_db) as db:
        db.execute("UPDATE arena_runs SET config_json=json_set(config_json,'$.variant','D') WHERE label='B'")
    with pytest.raises(arena.ArenaError, match="signature"):
        advance(temp_db, comparison, OPEN + timedelta(minutes=2))


def test_adverse_news_cancels_queued_buys_and_incomplete_day_is_excluded(temp_db, comparison):
    advance(temp_db, comparison, OPEN)
    advance(temp_db, comparison, OPEN + timedelta(seconds=30), news={"SPY": {}})
    book = books(temp_db, comparison)["C"]
    assert not book.positions and not book.waiting_entries
    advance(temp_db, comparison, CLOSE, close=True)
    assert not advance(temp_db, comparison, CLOSE, close=True)
    report = arena.build_arena_report(temp_db, comparison)
    assert report["comparison"]["valid_sessions"] == 0
    assert report["champion"]["benchmark"]["sessions"] == 0 and len(report["comparison"]["incomplete_sessions"]) == 1
    assert report["promotion"]["recommendation"] == "insufficient_data"


def monitor(db_path, experiment, opened, closed):
    at = opened + runner.MAX_GAP
    while at < closed:
        quotes = {s: quote(100., at) for s in SYMBOLS}
        assert runner.advance(db_path, experiment, as_of=at, bars={}, quotes=quotes, events={}, news={}, news_fresh=True)
        at += runner.MAX_GAP


def test_aligned_closes_spy_total_return_and_receivables(temp_db, comparison):
    advance(temp_db, comparison, OPEN)
    advance(temp_db, comparison, OPEN + timedelta(seconds=30))
    monitor(temp_db, comparison, OPEN, CLOSE)
    advance(temp_db, comparison, CLOSE, close=True, price=101.)
    before = books(temp_db, comparison)["B"]
    assert before.closing_peak == before.equity > before.initial_cash
    second = DAY + timedelta(days=1)
    opened, closed = session_bounds(second)
    action = {"events": {str(second): {"SPY": {"cash": 1., "split": 1., "pay_date": "2026-12-04"}}}, "errors": []}
    advance(temp_db, comparison, opened, day=second, actions=action)
    after = books(temp_db, comparison)["B"]
    assert after.cash == before.cash and after.receivables["2026-12-04"] == before.positions["SPY"]["quantity"]
    monitor(temp_db, comparison, opened, closed)
    advance(temp_db, comparison, closed, day=second, close=True, price=102.)
    report = arena.build_arena_report(temp_db, comparison)
    for item in [report["champion"], *report["challengers"]]:
        metrics = item["benchmark"]
        assert metrics["sessions"] == 2 and not metrics["blockers"]
        assert metrics["spy_price_return_pct"] == 2. and metrics["spy_return_pct"] == 3.
        assert metrics["evidence"] == "forward" and metrics["automatic_promotion"] is False
    assert all(item["paired"]["matched_days"] == 2 for item in report["challengers"])
    assert report["promotion"]["recommendation"] == "insufficient_data"


@pytest.mark.parametrize("change", ["unheld_dividend", "spy_dividend", "split"])
def test_next_day_owner_scoped_actions_must_match_unmodified_books(temp_db, comparison, monkeypatch, change):
    def load(db, symbols, day, owner, dividends):
        assert owner == DEFAULT_PROFILE_ID and day == str(DAY) and set(symbols) == set(SYMBOLS)
        assert dividends == {"SPY"}
        new = {"unheld_dividend": {"AAPL": {"cash": 1.}}, "spy_dividend": {"SPY": {"cash": 1.}},
               "split": {"SPY": {"split": 2.}}}[change]
        return {"events": {day: new}, "errors": []}

    advance(temp_db, comparison, OPEN, actions={"errors": ["Coverage pending"], "events": {}})
    advance(temp_db, comparison, OPEN + timedelta(seconds=30))
    monitor(temp_db, comparison, OPEN, CLOSE)
    advance(temp_db, comparison, CLOSE, close=True)
    assert runner.status(temp_db, DEFAULT_PROFILE_ID)["health"] == "verifying"
    assert arena.build_arena_report(temp_db, comparison)["champion"]["benchmark"]["sessions"] == 0
    monkeypatch.setattr(runner, "_actions", load)
    for _ in range(2):
        runner._verify_actions(temp_db, comparison, DAY + timedelta(days=1))
    report = arena.build_arena_report(temp_db, comparison)
    assert report["champion"]["benchmark"]["sessions"] == int(change != "split")
    assert bool(report["comparison"]["coverage_errors"]) == (change == "split")
    assert bool(report["comparison"].get("spy_dividend_corrections")) == (change == "spy_dividend")


def test_active_gap_refused_at_fill_and_stale_held_marks_defer_buys(temp_db, comparison):
    data = dict.fromkeys(SYMBOLS, series())
    data["AAPL"] = series(fresh=True)
    def tick(at, *, missing=False, price=100):
        quotes = {s: quote(price if s == "AAPL" else 100., at) for s in SYMBOLS}
        if missing:
            del quotes["SPY"]
        runner.advance(temp_db, comparison, as_of=at, bars=data, quotes=quotes,
                       events={"AAPL": {"status": "verified_clear"}}, news={}, news_fresh=True, actions=NO_ACTIONS)
    tick(OPEN)
    tick(OPEN + timedelta(seconds=30), price=104.)
    book = books(temp_db, comparison)["B"]
    assert set(book.positions) == {"SPY"}
    assert any(item["reason"] == "extended_at_fill" for item in
               arena.get_experiment(temp_db, comparison)["runs"][2]["latest"]["skipped_decisions"])
    at = OPEN + timedelta(minutes=1)
    pending = [{"symbol": "AAPL", "quantity": 1, "sleeve": "momentum", "stop_distance": 2.}]
    runner._fill(book, pending, arena._Snapshot(at, data, {"AAPL": quote(100., at)}, {}, {}),
                 {"signal_at": OPEN.isoformat()})
    assert book.waiting_entries == pending


def test_evaluator_failure_and_unknown_actions_block_all_books(temp_db, comparison, monkeypatch):
    def broken(**kwargs):
        raise ValueError("internal")
    monkeypatch.setattr(ms, "evaluate_portfolio", broken)
    advance(temp_db, comparison, OPEN, actions={"events": {}, "errors": ["SPY coverage unavailable"]})
    report = arena.build_arena_report(temp_db, comparison)
    assert report["champion"]["metrics"]["evaluator_failures"] == 1
    assert "SPY coverage unavailable" in report["champion"]["benchmark"]["blockers"]
    assert report["promotion"]["recommendation"] == "insufficient_data"


async def test_async_worker_one_snapshot_and_no_get_after_stop(temp_db, comparison, monkeypatch):
    from backend import schwab
    calls = []
    async def fetch(symbols):
        calls.append(tuple(symbols))
        return {s: quote(100, OPEN) for s in symbols}
    monkeypatch.setattr(schwab, "get_client", lambda: SimpleNamespace(level_one_quotes=fetch))
    monkeypatch.setattr(runner, "_actions", lambda *_: NO_ACTIONS)
    monkeypatch.setattr(runner, "_verdicts", lambda *_: ({}, {}))
    cache = dict(through=runner._previous(DAY), bars=dict.fromkeys(SYMBOLS, series()))
    await runner.run_once(temp_db, cache, clock=lambda: OPEN)
    assert calls == [SYMBOLS] and books(temp_db, comparison)["control"].decisions == 1
    arena.stop_experiment(temp_db, comparison, now=OPEN + timedelta(minutes=1))
    await runner.run_once(temp_db, cache, clock=lambda: OPEN + timedelta(minutes=2))
    assert calls == [SYMBOLS]


def test_paper_only_routes_protect_reads_writes_and_frozen_config(http, temp_db):
    owner, token = account(temp_db, "arena-first")
    second, other = account(temp_db, "arena-second")
    http.cookies.set(auth.COOKIE_NAME, token)
    data = {"profile_id": owner}
    assert http.post("/api/arena/comparison", json={**data, "variant": "D"}).status_code == 422
    live = {"X-Bullward-Environment": "paper, LIVE"}
    assert http.post("/api/arena/comparison", json=data, headers=live).status_code == 403
    response = http.post("/api/arena/comparison", json=data)
    assert response.status_code == 200
    key = response.json()["experiment_id"]
    assert http.get("/api/arena/status").json()["experiment_id"] == key
    path = f"/api/arena/experiments/{key}"
    assert http.get(path, headers=live).status_code == 403
    assert http.get("/api/arena/report").json()["comparison"]["version"] == ms.VARIANT_VERSION
    http.cookies.set(auth.COOKIE_NAME, other)
    assert http.get(path).status_code == 404
    assert http.get("/api/arena/report", params={"experiment_id": key}).status_code == 404
    assert http.get("/api/arena/status", params=data).status_code == 403
    assert http.post(f"{path}/stop", json={"profile_id": second}).status_code == 404
    assert http.get("/api/arena/experiments").json()["experiments"] == []
    assert runner.start_comparison(temp_db, second, SYMBOLS) != key


def test_forward_gate_can_pass_independently_and_each_failed_check_blocks(temp_db, comparison):
    """An independently passing Arena is an input to the final historical review."""
    day = DAY
    with arena.transaction(temp_db) as db:
        runs = arena._runs(db, comparison)
        for n in range(1, 127):
            while not session_bounds(day):
                day += timedelta(days=1)
            marks = {r["id"]: dict(equity=25_000 + (n if r["label"] == "C" else 0), api_spend=0.,
                                   turnover=100., open_stop_risk_pct=.01, code_signature=runner.CODE_SIGNATURE)
                     for r in runs}
            db.execute("""INSERT INTO arena_session_closes
                          (experiment_id,session,spy_open,spy_close,dividend,split,actions_hash,
                           action_errors_json,books_json,errors_json) VALUES (?,?,100,100,0,1,'','[]',?,'[]')""",
                       (comparison, str(day), json.dumps(marks)))
            day += timedelta(days=1)
        db.execute("UPDATE arena_comparisons SET progress_json=json_set(progress_json,'$.valid',126)")
    report = arena.build_arena_report(temp_db, comparison)
    c = report["challengers"][-1]
    assert report["promotion"]["ready_challengers"] == ["C"]
    assert not report["promotion"]["autonomous_promotion_allowed"]
    assert not c["benchmark"]["ready_for_human_review"]
    for field in ("coverage", "matched_days", "ahead_of_spy", "drawdown"):
        forward = dict(c["benchmark"], forward_checks=c["benchmark"]["forward_checks"] | {field: False})
        result = arena._recommend(c["metrics"], c["paired"], c["config"], forward)
        assert result["recommendation"] != "ready_for_human_review"
    with arena.transaction(temp_db) as db:
        db.execute("UPDATE arena_session_closes SET books_json=json_remove(books_json,?) WHERE session=?",
                   (f'$."{runs[0]["id"]}".code_signature', str(DAY)))
    assert not arena.build_arena_report(temp_db, comparison)["promotion"]["ready_challengers"]


def outage_day(db, experiment, day, *, price=100., actions=NO_ACTIONS, gap=True):
    """One session. With a gap, nothing is polled between the first minute and the close."""
    opened, closed = session_bounds(day)
    assert advance(db, experiment, opened, day=day, actions=actions)
    assert advance(db, experiment, opened + timedelta(seconds=30), day=day)
    if not gap:
        monitor(db, experiment, opened, closed)
    assert advance(db, experiment, closed, day=day, close=True, price=price)


def test_three_outages_are_allowed_and_the_fourth_is_final(temp_db, comparison):
    day, seen = DAY, []
    for n in range(1, 5):
        while not session_bounds(day):
            day += timedelta(days=1)
        outage_day(temp_db, comparison, day)
        state = runner.status(temp_db, DEFAULT_PROFILE_ID)
        seen.append((len(state["incomplete_sessions"]), state["health"], bool(state["coverage_errors"])))
        assert state["valid_sessions"] == 0 and state["allowed_incomplete"] == 3
        blockers = arena.build_arena_report(temp_db, comparison)["champion"]["benchmark"]["blockers"]
        assert bool(blockers) == (n == 4)
        day += timedelta(days=1)
    assert seen == [(1, "closed", False), (2, "closed", False), (3, "closed", False), (4, "incomplete", True)]
    while not session_bounds(day):
        day += timedelta(days=1)
    outage_day(temp_db, comparison, day, gap=False)
    assert runner.status(temp_db, DEFAULT_PROFILE_ID)["health"] == "incomplete"      # a good day does not undo it


def test_outage_day_keeps_its_loss_and_dividend_without_counting(temp_db, comparison):
    outage_day(temp_db, comparison, DAY, gap=False, price=101.)
    second = DAY + timedelta(days=1)
    action = {"events": {str(second): {"SPY": {"cash": 1., "split": 1., "pay_date": "2026-12-04"}}}, "errors": []}
    outage_day(temp_db, comparison, second, price=90., actions=action)
    report = arena.build_arena_report(temp_db, comparison)
    b = next(c["benchmark"] for c in report["challengers"] if c["label"] == "B")
    assert b["sessions"] == report["comparison"]["valid_sessions"] == 1 and not b["blockers"]
    assert b["end_date"] == str(second) and b["spy_price_return_pct"] == -10. and b["spy_return_pct"] == -9.
    assert b["return_pct"] < 0 and b["drawdown_pct"] > 0
    assert list(report["comparison"]["incomplete_sessions"]) == [str(second)]
    from backend import spy_research
    with arena.transaction(temp_db) as db:
        db.execute("INSERT INTO spy_forward(experiment_id,profile_id,fingerprint) VALUES (?,?,?)",
                   (comparison, DEFAULT_PROFILE_ID, spy_research.fingerprint()))
    spy_research._compute_forward(temp_db, DEFAULT_PROFILE_ID)
    page = spy_research.forward_report(temp_db, DEFAULT_PROFILE_ID)
    assert page["verified"] and page["valid_sessions"] == 1 and page["allowed_incomplete"] == 3
    assert runner.NEWS_GAP in page["incomplete_sessions"][str(second)]


def test_only_outages_are_forgiven():
    gaps = [runner.STOP_GAP + "SPY.", runner.NEWS_GAP, runner.OPEN_GAP, runner.POLL_GAP, runner.END_GAP]
    assert runner.only_outages(gaps)
    for other in ("B evaluator failed (ValueError).", "Unverified post-split price basis for SPY.", "Incomplete daily history for SPY.",
                  "Corporate actions changed after the 2026-12-01 simulation."):
        assert not runner.only_outages([*gaps, other])
        state = dict(day=str(DAY), last=arena.stamp(CLOSE), errors=[other], action_errors=[], news_at=arena.stamp(CLOSE))
        runner._close([], arena._Snapshot(CLOSE, {}, {}, {}, {}), state)
        assert state["incomplete"] and "gaps" not in state and runner.open_errors(state) == [other]
    assert [runner.allowed_gaps(n) for n in (0, 126, 167, 168, 252)] == [3, 3, 3, 4, 6]


def test_later_verification_of_an_outage_day_does_not_end_the_comparison(temp_db, comparison, monkeypatch):
    unknown = {"events": {}, "errors": ["Dividends for SPY are not verified."]}
    outage_day(temp_db, comparison, DAY, actions=unknown)
    assert runner.status(temp_db, DEFAULT_PROFILE_ID)["health"] == "verifying"
    monkeypatch.setattr(runner, "_actions", lambda *a: NO_ACTIONS)
    runner._verify_actions(temp_db, comparison, DAY + timedelta(days=1))
    state = runner.status(temp_db, DEFAULT_PROFILE_ID)
    assert state["health"] == "closed" and not state["coverage_errors"] and state["valid_sessions"] == 0
    assert list(state["incomplete_sessions"]) == [str(DAY)]


def test_quote_miss_can_recover_but_prolonged_loss_of_protection_invalidates(temp_db, comparison):
    advance(temp_db, comparison, OPEN)
    advance(temp_db, comparison, OPEN + timedelta(seconds=30))
    for minute in (1, 2, 4, 7):
        at = OPEN + timedelta(minutes=minute)
        advance(temp_db, comparison, at, quote_at=at if minute == 2 else at - timedelta(seconds=6))
        assert not runner.status(temp_db, DEFAULT_PROFILE_ID)["coverage_errors"]
    # A good quote after the deadline must not erase a gap that already occurred.
    advance(temp_db, comparison, OPEN + timedelta(minutes=7, seconds=1))
    assert "Stop monitoring gap for SPY." in runner.status(temp_db, DEFAULT_PROFILE_ID)["coverage_errors"]
    state = {}
    funds = SimpleNamespace(positions={"SGOV": {"state": None}, "SHY": {"state": None}})
    runner._check_protection([funds], arena._Snapshot(CLOSE, {}, {}, {}, {}), state)
    assert not state.get("errors")


def test_action_fingerprint_tracks_all_splits_and_only_overnight_pay_dates():
    facts = {"SPY": {"cash": 1., "pay_date": "2026-12-07"}, "AAPL": {"cash": 2.}}
    held = {"SPY", "AAPL"}
    initial = runner._actions_hash(facts, held)
    assert runner._actions_hash(facts | {"META": {"cash": 1.}}, held) == initial
    assert runner._actions_hash(facts | {"SPY": {"cash": 1.}}, held) != initial
    assert runner._actions_hash(facts, set()) == runner._actions_hash({"SPY": {"cash": 1.}}, set())
    assert runner._actions_hash(facts | {"MSFT": {"split": 2.}}, held) != initial
    assert runner._actions_hash(facts | {"SPY": {"cash": 2.}}, held) != initial
    assert runner._actions_hash(facts | {"AAPL": {"cash": 2., "pay_date": "2026-12-07"}}, held) != initial


@pytest.mark.parametrize("factor", [2., .5])
def test_split_cannot_trigger_exit_from_old_basis_and_stays_excluded(temp_db, comparison, factor):
    advance(temp_db, comparison, OPEN)
    advance(temp_db, comparison, OPEN + timedelta(seconds=30), price=103.)
    advance(temp_db, comparison, CLOSE, close=True, price=103.)
    old = books(temp_db, comparison)["B"].positions["SPY"]
    assert old["quantity"] == 48
    day = DAY + timedelta(days=1)
    at = session_bounds(day)[0]
    actions = {"events": {str(day): {"SPY": {"split": factor}}}, "errors": []}
    advance(temp_db, comparison, at, day=day, price=103. / factor, actions=actions)
    advance(temp_db, comparison, at + timedelta(seconds=30), day=day, price=103. / factor)
    book = books(temp_db, comparison)["B"]
    position = book.positions["SPY"]
    assert position["quantity"] == 48 * factor and not book.waiting_exits
    assert position["state"]["stop"] == pytest.approx(old["state"]["stop"] / factor)
    assert "Unverified post-split price basis for SPY." in runner.status(temp_db, DEFAULT_PROFILE_ID)["coverage_errors"]
    # Next session's newest price can look correct while older bars are still on the wrong basis.
    mixed = series(day + timedelta(days=1))
    mixed[-1].update(open=100 / factor, close=100 / factor)
    assert not runner._basis_matches(mixed, str(day), factor, quote(100 / factor, at), at)
    for bar in mixed[:-1]:
        bar["close"] /= factor
    assert runner._basis_matches(mixed, str(day), factor, quote(100 / factor, at), at)


async def test_split_bypasses_memory_and_sqlite_caches_even_after_restart(temp_db, monkeypatch):
    prior = runner._previous(DAY)
    old = series()
    cache = {"through": prior, "bars": dict.fromkeys(SYMBOLS, old)}
    seen = []
    async def fetch(name, interval, start, end):
        seen.append(name)
        return [dict(bar, close=bar["close"] / 2,
                     ts_ms=int(datetime.fromisoformat(bar["timestamp"]).timestamp() * 1000)) for bar in old]
    def cached(db, symbols, day):
        assert "SPY" not in symbols
        return dict.fromkeys(symbols, series(count=260))
    monkeypatch.setattr(runner, "_cached_bars", cached)
    monkeypatch.setattr(runner.history, "fetch_schwab", fetch)
    for current in (cache, cache, {}):
        bars = await runner._history_for(temp_db, current, prior, DAY, {"SPY"})
        assert bars["SPY"][-1]["close"] == 50
    assert seen == ["SPY", "SPY"]


async def test_code_mismatch_is_permanent_even_after_reverting(temp_db, comparison, monkeypatch):
    signature = runner.CODE_SIGNATURE
    assert runner.status(temp_db, DEFAULT_PROFILE_ID)["code_signature"] == signature
    assert {"ticker_ranking", "timeframes", "backtest", "history", "event_calendar",
            "news_watch", "news_store"} <= set(runner.CODE_MODULES)
    monkeypatch.setattr(runner, "CODE_SIGNATURE", "new-build")
    await runner.run_once(temp_db, {}, clock=lambda: OPEN)
    monkeypatch.setattr(runner, "CODE_SIGNATURE", signature)
    assert not advance(temp_db, comparison, OPEN + timedelta(minutes=1))
    status = runner.status(temp_db, DEFAULT_PROFILE_ID)
    assert status["status"] == "stopped" and "signature" in status["detail"]
    assert arena.build_arena_report(temp_db, comparison)["comparison"]["coverage_errors"]


CLEAR = {s: {"blocked": False, "status": "verified_clear"} for s in SYMBOLS}
UNDATED = {"blocked": False, "status": "calendar_unavailable"}


@pytest.mark.parametrize("status", ["blocked_earnings", "calendar_unavailable"])
def test_only_a_known_blackout_blocks_and_missing_earnings_dates_are_reported(temp_db, comparison, status):
    known = status == "blocked_earnings"
    event = {"blocked": True, "status": status} if known else UNDATED
    runner.advance(temp_db, comparison, as_of=OPEN, bars=dict.fromkeys(SYMBOLS, series()) | {"AAPL": series(fresh=True)},
                   quotes={s: quote(100, OPEN) for s in SYMBOLS}, news={}, actions=NO_ACTIONS, events=CLEAR | {"AAPL": event})
    waiting = {key: [e["symbol"] for e in book.waiting_entries] for key, book in books(temp_db, comparison).items()}
    assert all(("AAPL" in waiting[key]) != known for key in "ABC")
    def shown():
        found = runner.status(temp_db, DEFAULT_PROFILE_ID)
        return found["undated_stocks"], found["limitation"], found["detail"]
    assert runner.status(temp_db, DEFAULT_PROFILE_ID)["coverage_errors"] == []
    limited = ([], None, None) if known else (
        ["AAPL"], "Earnings dates missing for 1 stock(s). No earnings blackout applied to them.", None)
    assert shown() == limited
    # An FOMC blackout on the next day hides the missing dates. The limit of this comparison remains.
    advance(temp_db, comparison, CLOSE, close=True)
    later = DAY + timedelta(days=1)
    advance(temp_db, comparison, session_bounds(later)[0], day=later,
            events={s: {"blocked": True, "status": "blocked_fomc"} for s in SYMBOLS})
    assert shown() == limited


def test_earnings_dates_lost_during_the_day_count_only_for_stocks_that_were_used(temp_db, comparison):
    data = dict.fromkeys(SYMBOLS, series()) | {"AAPL": series(fresh=True), "MSFT": series()[:-1]}
    def step(at, events, bars):
        runner.advance(temp_db, comparison, as_of=at, bars=bars, quotes={s: quote(100, at) for s in SYMBOLS},
                       news={}, news_fresh=True, actions=NO_ACTIONS, events=events)
        return runner.status(temp_db, DEFAULT_PROFILE_ID)["undated_stocks"]
    # MSFT has no current candle, so nobody judged it without its dates.
    assert step(OPEN, CLEAR | {"MSFT": UNDATED}, data) == []
    used = {e["symbol"] for book in books(temp_db, comparison).values() for e in book.waiting_entries}
    used = sorted(name for name in used if not universe.is_etf(name))
    assert "AAPL" in used and "MSFT" not in used
    assert step(OPEN + timedelta(seconds=30), dict.fromkeys(SYMBOLS, UNDATED), data) == used
    assert "AAPL" in books(temp_db, comparison)["A"].positions


def test_news_requires_a_recent_success(temp_db, comparison):
    data = dict.fromkeys(SYMBOLS, series())
    data["AAPL"] = series(fresh=True)
    runner.advance(temp_db, comparison, as_of=OPEN, bars=data, quotes={s: quote(100, OPEN) for s in SYMBOLS},
                   events={}, news={}, actions=NO_ACTIONS)
    active = books(temp_db, comparison)
    assert active["B"].waiting_entries[0]["symbol"] == "SPY"
    missing = "No recent successful market news fetch."
    assert missing not in runner.status(temp_db, DEFAULT_PROFILE_ID)["coverage_errors"]
    late = OPEN + runner.MAX_GAP + timedelta(seconds=30)
    runner.advance(temp_db, comparison, as_of=late, bars={}, quotes={s: quote(100, late) for s in SYMBOLS},
                   events={}, news={}, actions=NO_ACTIONS)
    assert missing in runner.status(temp_db, DEFAULT_PROFILE_ID)["coverage_errors"]
    news_store.record_coverage(temp_db, None, fetched_at=OPEN, window_start_utc=OPEN - timedelta(hours=1),
                               window_end_utc=OPEN, status="ok", article_count=0)
    assert runner._news_fresh(temp_db, OPEN)
    assert not runner._news_fresh(temp_db, OPEN + news_store.FRESH_FOR + timedelta(seconds=1))


@pytest.mark.parametrize("missed", [True, False])
def test_missing_session_or_fractional_split_freezes_last_intact_books(temp_db, comparison, missed):
    advance(temp_db, comparison, OPEN)
    advance(temp_db, comparison, OPEN + timedelta(seconds=30))
    advance(temp_db, comparison, CLOSE, close=True)
    before = arena.get_experiment(temp_db, comparison)["runs"]
    day = DAY + timedelta(days=2 if missed else 1)
    actions = {"events": {str(day): {"SPY": {"split": .5}}}, "errors": []}
    assert not advance(temp_db, comparison, session_bounds(day)[0], day=day, actions=actions)
    status = runner.status(temp_db, DEFAULT_PROFILE_ID)
    assert status["status"] == "stopped"
    assert ("Missed" if missed else "Fractional") in status["detail"]
    after = arena.get_experiment(temp_db, comparison)["runs"]
    assert [r["latest"] for r in after] == [r["latest"] for r in before]


@pytest.mark.parametrize("back,health", [(9, "monitoring"), (10, "incomplete")])
def test_short_news_gap_is_tolerated_but_recovery_never_hides_a_long_one(temp_db, comparison, back, health):
    def tick(minute, fresh):
        at = OPEN + timedelta(minutes=minute)
        assert runner.advance(temp_db, comparison, as_of=at, bars={} if minute else dict.fromkeys(SYMBOLS, series()),
                              quotes={s: quote(100., at) for s in SYMBOLS}, events={}, news={}, news_fresh=fresh,
                              actions=NO_ACTIONS)
        return runner.status(temp_db, DEFAULT_PROFILE_ID)["health"]
    assert tick(0, False) == "monitoring"
    assert tick(4, True) == "monitoring"
    for minute in range(5, back):
        assert tick(minute, False) == "monitoring"
    assert tick(back, True) == health             # the first fresh poll reports the gap that it ends
    assert tick(back + 1, True) == health


@pytest.mark.parametrize("minutes,errors", [(5, []), (6, ["No recent successful market news fetch."])])
def test_close_checks_the_last_news_fetch_too(minutes, errors):
    state = dict(day=str(DAY), last=arena.stamp(CLOSE), errors=[], action_errors=[],
                 news_at=arena.stamp(CLOSE - timedelta(minutes=minutes)))
    runner._close([], arena._Snapshot(CLOSE, {}, {}, {}, {}), state)
    assert state["errors"] == errors and state["valid"] == int(not errors)


def test_buys_wait_for_current_news_and_the_cash_fund_waits_behind_them(temp_db, comparison):
    advance(temp_db, comparison, OPEN)
    book = books(temp_db, comparison)["B"]
    book.waiting_entries = []
    book.entry_state["macro"] = dict(label="cautious", scalar=.5)
    stock = {"symbol": "SPY", "quantity": 5, "sleeve": "spy_core", "stop_distance": 2.,
             "exit_profile": ms.sleeve_profile(ms.CORE, runner.CONFIG).to_dict()}
    fund = {"symbol": "SGOV", "quantity": 3, "sleeve": "defensive"}
    data = dict.fromkeys(("SPY", "SGOV"), series())
    def fill(minute, fresh):
        at = OPEN + timedelta(minutes=minute)
        pending, book.waiting_entries, book.fills, book.skips = book.waiting_entries or [fund, stock], [], [], []
        snapshot = arena._Snapshot(at, data, {s: quote(100., at) for s in data}, {}, {})
        runner._fill(book, pending, snapshot, {"signal_at": arena.stamp(OPEN)}, fresh)
        return [f["symbol"] for f in book.fills], [s["reason"] for s in book.skips]
    assert fill(1, False) == ([], ["news_not_fresh"])
    assert [e["symbol"] for e in book.waiting_entries] == ["SPY", "SGOV"]
    assert fill(2, True) == (["SPY", "SGOV"], [])
    book.waiting_entries = [fund, stock]
    assert fill(6, False) == ([], ["expired_signal"] * 2) and not book.waiting_entries


def test_first_stop_moves_at_the_entry_close_like_the_lab(temp_db, comparison):
    from backend.sim_lab_book import LabBook
    advance(temp_db, comparison, OPEN)
    advance(temp_db, comparison, OPEN + timedelta(seconds=30))
    advance(temp_db, comparison, OPEN + timedelta(minutes=1), price=104.)
    before = books(temp_db, comparison)["B"].positions["SPY"]["state"]
    advance(temp_db, comparison, CLOSE, close=True, price=103.)
    position = books(temp_db, comparison)["B"].positions["SPY"]
    moved = position["state"]
    assert moved["stop"] > before["stop"] and moved["stop_reason"] == "trailing_stop"
    assert moved["high_water"] == before["high_water"] < 104.          # best bid since the fill, not the candle's high
    lab = LabBook(0., {}, 1.)
    lot = dict(playbook="spy_core", symbol="SPY", profile=ms.sleeve_profile(ms.CORE, runner.CONFIG), atr=1.,
               state=arena.exits.ExitState(**before), low_water=100.)
    lab.lots["SPY"] = [lot]
    history = series(DAY + timedelta(days=1))
    history[-1].update(open=100., close=103., high=103., low=99.)
    lab.step(lot, dict(history[-1], high=before["high_water"]), CLOSE, session_bounds(DAY),
             atr=arena._Snapshot(CLOSE, {"SPY": history}, {}, {}, {}).last_atr("SPY"))
    assert moved["stop"] == pytest.approx(lot["state"].stop)


def test_candle_of_an_addition_day_never_triggers_the_tightened_stop(temp_db, comparison):
    from backend.sim_lab_book import LabBook
    advance(temp_db, comparison, OPEN)
    advance(temp_db, comparison, OPEN + timedelta(seconds=30))
    advance(temp_db, comparison, CLOSE, close=True)
    book = books(temp_db, comparison)["B"]
    held, days = book.positions["SPY"], [DAY + timedelta(days=n) for n in (1, 2, 3)]
    def snapshot(at, price=None, **candle):
        history = series(at.date() + timedelta(days=not price))
        history[-1].update(candle)
        return arena._Snapshot(at, {"SPY": history}, {"SPY": quote(price, at)} if price else {}, {}, {})
    book.protect(snapshot(session_bounds(days[0])[1]))        # one ordinary session after the first purchase
    first_stop, (opened, closed) = held["state"]["stop"], session_bounds(days[1])
    assert held["bars_through"] == arena.stamp(session_bounds(days[0])[0])
    # The open at 101 is above the first stop and below the one that the addition at 105 sets.
    book._buy({"symbol": "SPY", "quantity": 5, "sleeve": "spy_core", "stop_distance": 2.},
              snapshot(opened + timedelta(seconds=30), 105.))
    before = json.loads(json.dumps(held["state"]))
    assert first_stop < 101 < before["stop"]
    state = dict(day=str(days[1]), last=arena.stamp(closed), last_bid={"SPY": arena.stamp(closed)}, errors=[],
                 action_errors=[], news_at=arena.stamp(closed))
    closing = snapshot(closed, open=101., low=101., high=111., close=110.)
    runner._close([book], closing, state)
    assert not state["errors"] and book.positions["SPY"] is held and held["quantity"] > 5
    # The stop still moves at this close, as in the Lab.
    lot = dict(playbook="spy_core", symbol="SPY", profile=ms.sleeve_profile(ms.CORE, runner.CONFIG), atr=1.,
               state=arena.exits.ExitState(**before), low_water=100.)
    lab = LabBook(0., {}, 1.)
    lab.lots["SPY"] = [lot]
    lab.step(lot, dict(open=105., low=105., high=110., close=110.), closed, session_bounds(days[1]),
             atr=closing.last_atr("SPY"), cost_allowance_per_unit=2 * arena.costs.fill_friction("SPY", held["entry_price"], closed))
    assert held["state"]["stop"] == pytest.approx(lot["state"].stop) and held["state"]["stop"] > before["stop"]
    # From the next session on, the whole candle counts again.
    moved = held["state"]["stop"]
    closed = session_bounds(days[2])[1]
    book.protect(snapshot(closed, open=110., low=moved - .1, high=110., close=110.))
    assert not book.positions and book.fills[-1]["reason"] == "trailing_stop"
