"""Forward comparison regressions at the boundaries between sessions."""
import copy
from datetime import timedelta
import json
from types import SimpleNamespace

import pytest

from backend import arena_runner as runner, benchmark, schwab, shadow_arena as arena, spy_research as research
from backend.tests.test_active_comparison import (
    DAY, OPEN, CLOSE, NO_ACTIONS, SYMBOLS, DEFAULT_PROFILE_ID as OWNER, advance, books,
    comparison, outage_day, quote, series, session_bounds,
)
from backend.tests.test_portfolio_benchmark import series as historical_series


def bind(db_path, experiment):
    with arena.transaction(db_path) as db:
        db.execute("INSERT INTO spy_forward(experiment_id,profile_id,fingerprint) VALUES (?,?,?)",
                   (experiment, OWNER, research.fingerprint()))


async def test_late_first_poll_uses_one_outage(temp_db, comparison, monkeypatch):
    at = OPEN + timedelta(minutes=11)

    async def quotes(tickers):
        return {s: quote(100, at) for s in tickers}

    monkeypatch.setattr(schwab, "get_client", lambda: SimpleNamespace(level_one_quotes=quotes))
    monkeypatch.setattr(runner, "_verdicts", lambda *_: ({}, {}))
    monkeypatch.setattr(runner, "_actions", lambda *_: NO_ACTIONS)
    monkeypatch.setattr(runner, "_news_fresh", lambda *_: True)
    cache = dict(through=runner._previous(DAY), bars=dict.fromkeys(SYMBOLS, series()))
    await runner.run_once(temp_db, cache, clock=lambda: at)
    assert advance(temp_db, comparison, CLOSE, close=True)
    state = runner.status(temp_db, OWNER)
    assert state["health"] == "closed" and not state["coverage_errors"]
    assert runner.OPEN_GAP in state["incomplete_sessions"][str(DAY)]
    assert not state["valid_sessions"] and not any(b.positions for b in books(temp_db, comparison).values())


def test_uncounted_profit_does_not_retry_milestone(temp_db, comparison, monkeypatch):
    bind(temp_db, comparison)
    hist = benchmark.report(historical_series(), 100)
    results = [dict(scenario=case, variant=variant, current_code=True, matched_inputs=True, frozen_at="2025-01-02",
                    benchmark=hist, checks={"existing": True}, net=35)
               for case, variant, _ in research.matrix("2025-01-01")]
    monkeypatch.setattr(research, "historical", lambda *a: results)
    days = [d for year in (DAY.year, DAY.year + 1) for d in benchmark._year_sessions(year) if d >= DAY]
    gap = str(days[126])
    for start, stop in ((0, 126), (126, 127), (127, 128), (128, 190)):
        with arena.transaction(temp_db) as db:
            runs = arena._runs(db, comparison)
            for i in range(start, stop):
                marks = {r["id"]: dict(equity=25_000 + (100 if r["label"] == "C" and i >= 126 else 0),
                                       api_spend=0., turnover=100., open_stop_risk_pct=.01,
                                       code_signature=runner.CODE_SIGNATURE, overnight=[]) for r in runs}
                day = str(days[i])
                errors = [runner.NEWS_GAP] if day == gap else []
                db.execute("""INSERT INTO arena_session_closes
                          (experiment_id,session,spy_open,spy_close,dividend,split,actions_hash,
                           action_errors_json,books_json,errors_json) VALUES (?,?,100,100,0,1,'','[]',?,?)""",
                           (comparison, day, json.dumps(marks), json.dumps(errors)))
            state = dict(day=day, last_close=day, valid=stop - int(stop > 126), errors=errors,
                         code_signature=runner.CODE_SIGNATURE, gaps={gap: [runner.NEWS_GAP]} if stop > 126 else {})
            db.execute("UPDATE arena_comparisons SET health='closed', progress_json=?", (json.dumps(state),))
        research._compute_forward(temp_db, OWNER)
        page = research.overview(temp_db, OWNER)["arena"]
        c = next(b for b in page["books"] if b["variant"] == "C")
        assert page["verified"] and c["benchmark"]["sessions"] == state["valid"]
        assert c["benchmark"]["return_pct"] == (0.4 if stop > 126 else 0.)
        assert c["review"]["ready_for_human_review"] == (stop == 190)


@pytest.mark.parametrize("pay", [None, "2026-12-04"])
def test_held_spy_pay_date_change_blocks_evidence(temp_db, comparison, monkeypatch, pay):
    outage_day(temp_db, comparison, DAY)
    second = DAY + timedelta(days=1)

    def event(date, errors):
        return dict(events={str(second): {"SPY": dict(cash=1., split=1., pay_date=date)}}, errors=errors)

    assert "SPY" in books(temp_db, comparison)["B"].positions
    outage_day(temp_db, comparison, second, actions=event(pay, ["Provisional"]))
    monkeypatch.setattr(runner, "_actions", lambda *_: event("2026-12-02", []))
    runner._verify_actions(temp_db, comparison, second + timedelta(days=1))
    state = runner.status(temp_db, OWNER)
    expected = "Corporate actions changed" if pay else "Missing dividend payment date for held SPY"
    assert state["health"] == "incomplete" and expected in state["detail"]
    assert any("Corporate actions changed" in reason for reason in state["coverage_errors"])


def test_late_mismatch_removes_outage_while_monitoring(temp_db, comparison, monkeypatch):
    bind(temp_db, comparison)
    outage_day(temp_db, comparison, DAY)
    second = DAY + timedelta(days=1)
    outage_day(temp_db, comparison, second, actions=dict(events={}, errors=["Provisional"]))
    third = second + timedelta(days=1)
    advance(temp_db, comparison, session_bounds(third)[0], day=third)
    corrected = dict(events={str(second): {"SPY": dict(cash=1.)}}, errors=[])
    monkeypatch.setattr(runner, "_actions", lambda *_: corrected)
    runner._verify_actions(temp_db, comparison, third)
    research._compute_forward(temp_db, OWNER)
    page = research.forward_report(temp_db, OWNER)
    assert page["health"] == "incomplete" and "Corporate actions changed" in page["detail"]
    assert str(second) not in page["incomplete_sessions"] and not page["verified"]
    assert page["books"][0]["benchmark"]["end_date"] == str(DAY)


def test_delayed_verification_before_fourth_gap(temp_db, comparison, monkeypatch):
    with arena.transaction(temp_db) as db:
        state = dict(code_signature=runner.CODE_SIGNATURE, valid=167,
                     gaps={str(d): [runner.NEWS_GAP] for d in ("2026-07-08", "2026-08-11", "2026-11-03")})
        db.execute("UPDATE arena_comparisons SET progress_json=?", (json.dumps(state),))
    outage_day(temp_db, comparison, DAY, gap=False, actions=dict(events={}, errors=["Provisional"]))
    second = DAY + timedelta(days=1)
    outage_day(temp_db, comparison, second)
    assert runner.status(temp_db, OWNER)["health"] == "verifying"
    monkeypatch.setattr(runner, "_actions", lambda *_: NO_ACTIONS)
    runner._verify_actions(temp_db, comparison, second + timedelta(days=1))
    state = runner.status(temp_db, OWNER)
    assert state["valid_sessions"] == 168 and len(state["incomplete_sessions"]) == state["allowed_incomplete"] == 4
    assert state["health"] == "closed" and not state["coverage_errors"]


def test_core_topup_next_open(temp_db, comparison):
    outage_day(temp_db, comparison, DAY, gap=False)
    book = books(temp_db, comparison)["B"]
    held = book.positions["SPY"]
    # Begin at reduced exposure, as after a prior rebalance.
    book._sell(held, held["quantity"] - 24, 100., 100., "core_rebalance", CLOSE)
    book.fills.clear()
    new_day = DAY + timedelta(days=7)
    opening, closing = session_bounds(new_day)
    following = session_bounds(new_day + timedelta(days=1))[0]
    past = series(new_day)

    def snap(at, bars, px):
        return arena._Snapshot(at, {"SPY": bars}, {"SPY": quote(px, at)} if px else {}, {}, {})

    old_stop = held["state"]["stop"]
    first = snap(opening, past, 98.50)
    runner._protect(book, first)
    runner._signal(book, first, ["SPY"])
    after = snap(opening + timedelta(seconds=30), past, 101.50)
    planned = runner._protect(book, after)
    runner._fill(book, planned, after, {"signal_at": arena.stamp(opening)})
    assert held["quantity"] > 24 and old_stop < 98.5 < held["state"]["stop"]
    bars = [*past, dict(timestamp=opening.isoformat(), interval="1d", open=98.5, low=98.5, high=104., close=103.)]
    state = dict(day=str(new_day), last=arena.stamp(closing), last_bid={"SPY": arena.stamp(closing)},
                 errors=[], action_errors=[], news_at=arena.stamp(closing))
    runner._close([book], snap(closing, bars, None), state)
    assert book.positions["SPY"] is held
    following_snap = snap(following, bars, 103.)
    runner._protect(book, following_snap)
    alternate = copy.deepcopy(book)
    runner._signal(book, following_snap, ["SPY"])
    same_after_fill = [*past, dict(bars[-1], open=101.5, low=101.5)]
    runner._signal(alternate, snap(following, same_after_fill, 103.), ["SPY"])
    assert book.waiting_exits == alternate.waiting_exits == {}
    runner._protect(book, snap(following + timedelta(seconds=30), bars, 103.))
    assert book.positions["SPY"] is held
    runner._protect(book, snap(following + timedelta(seconds=60), bars, 98.))
    assert "SPY" not in book.positions


def test_split_on_day_of_purchase(temp_db, comparison, monkeypatch):
    past = dict.fromkeys(SYMBOLS, series())

    def poll(at):
        quotes = {s: quote(50. if s == "AAPL" else 100., at) for s in SYMBOLS}
        return runner.advance(temp_db, comparison, as_of=at, bars=past if at <= OPEN + timedelta(minutes=1) else {},
                              quotes=quotes, events={}, news={}, news_fresh=True,
                              actions=dict(events={}, errors=["Provisional"]))

    assert poll(OPEN) and poll(OPEN + timedelta(seconds=30))
    assert "AAPL" in books(temp_db, comparison)["control"].positions
    at = OPEN + runner.MAX_GAP
    while at < CLOSE:
        assert poll(at)
        at += runner.MAX_GAP
    closing = dict.fromkeys(SYMBOLS, series(DAY + timedelta(days=1)))
    closing["AAPL"] = [dict(b, **{k: b[k] / 2 for k in ("open", "high", "low", "close")}) for b in closing["AAPL"]]
    assert runner.advance(temp_db, comparison, as_of=CLOSE, bars=closing, quotes={}, events={}, news={}, closing=True)

    def verified(db, names, day, owner, dividend_symbols):
        assert "AAPL" in names and dividend_symbols == {"SPY"}
        return dict(events={day: {"AAPL": dict(split=2.)}}, errors=[])

    monkeypatch.setattr(runner, "_actions", verified)
    runner._verify_actions(temp_db, comparison, DAY + timedelta(days=1))
    state = runner.status(temp_db, OWNER)
    assert state["valid_sessions"] == 0 and "Corporate actions changed" in state["detail"]


@pytest.mark.parametrize("recover", [True, False])
def test_split_basis_waits_for_fresh_quote_without_delaying_other_stops(temp_db, comparison, recover):
    outage_day(temp_db, comparison, DAY, gap=False)
    day = DAY + timedelta(days=1)
    opened = session_bounds(day)[0]
    data = dict.fromkeys(SYMBOLS, series(day))
    before = books(temp_db, comparison)["B"].positions["SPY"]["quantity"]
    event = dict(events={str(day): {"MSFT": dict(split=2.), "SPY": dict(cash=1., pay_date="2026-12-09")}},
                 errors=[])

    def tick(at, stale):
        quotes = {s: quote(100., at) for s in SYMBOLS}
        quotes["SPY"] = quote(92., at)
        quotes["MSFT"] = quote(100., at - timedelta(seconds=6) if stale else at)
        assert runner.advance(temp_db, comparison, as_of=at, bars=data, quotes=quotes, events={}, news={},
                              news_fresh=True, actions=event)

    tick(opened, True)
    book = books(temp_db, comparison)["B"]
    assert "SPY" not in book.positions and not book.waiting_entries
    assert not runner.status(temp_db, OWNER)["coverage_errors"]
    tick(opened + (timedelta(seconds=30) if recover else runner.ENTRY_WINDOW), not recover)
    updated = books(temp_db, comparison)["B"]
    assert updated.receivables == {"2026-12-09": before}
    assert updated.decisions == book.decisions + 1
    assert "SPY" not in {e["symbol"] for e in updated.waiting_entries}
    errors = runner.status(temp_db, OWNER)["coverage_errors"]
    assert ("Unverified post-split price basis for MSFT." in errors) == (not recover)


@pytest.mark.parametrize("delay,missing", [(0, "bid"), (0, "until_late"), (11, "stale"), (11, "candles")])
async def test_transient_split_evidence_across_opening_window(temp_db, comparison, monkeypatch, delay, missing):
    at = OPEN + timedelta(minutes=delay)
    initial = at
    requested = []

    async def quotes(tickers):
        data = {s: quote(100., at) for s in tickers}
        if at == initial and missing != "candles":
            if missing == "bid":
                data["MSFT"].pop("bid")
            else:
                data["MSFT"] = quote(100., at - timedelta(seconds=6))
        return data

    async def daily(path, tickers, through, *, refresh):
        requested.append(tuple(tickers))
        if missing == "candles" and at == initial:
            raise TimeoutError
        return dict.fromkeys(tickers, series())

    event = dict(events={str(DAY): {"MSFT": dict(split=2.)}}, errors=[])
    monkeypatch.setattr(schwab, "get_client", lambda: SimpleNamespace(level_one_quotes=quotes))
    monkeypatch.setattr(runner, "_daily", daily)
    monkeypatch.setattr(runner, "_verdicts", lambda *_: ({}, {}))
    monkeypatch.setattr(runner, "_actions", lambda *_: event)
    monkeypatch.setattr(runner, "_news_fresh", lambda *_: True)
    cache = {}
    await runner.run_once(temp_db, cache, clock=lambda: at)
    assert books(temp_db, comparison)["control"].decisions == 0
    at += timedelta(minutes=11) if missing == "until_late" else timedelta(seconds=30)
    await runner.run_once(temp_db, cache, clock=lambda: at)
    state = runner.status(temp_db, OWNER)
    assert runner.only_outages(state["coverage_errors"])
    if missing == "bid":
        assert not state["coverage_errors"] and books(temp_db, comparison)["control"].decisions == 1
    else:
        assert runner.OPEN_GAP in state["coverage_errors"]
        assert requested[-1] == ("MSFT",) and books(temp_db, comparison)["control"].decisions == 0
