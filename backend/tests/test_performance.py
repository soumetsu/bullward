"""Prompt 96: the paper automation performance journal, report cards, digest, daily AI review and read routes."""
import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from backend import ai_router, auth, main, paper, paper_automation as pa, performance, performance_review, workspace
from backend.tests.test_wave2_automation import trade as snapshot


OPEN = datetime(2026, 12, 18, 14, 30, tzinfo=UTC)        # Friday 09:30 ET
SESSION = "2026-12-18"
PROFILE = workspace.DEFAULT_PROFILE_ID
NOW = OPEN + timedelta(hours=8)


@pytest.fixture(autouse=True)
def fresh_cards():
    """Run summaries are cached for a minute per database and run; every test starts without them."""
    performance._cards.clear()
    performance._wanted.clear()
    yield
    performance._cards.clear()
    performance._wanted.clear()


def start(db, book="live"):
    return pa.start_automation(db, pa.AutomationStart(legacy_mode=True, symbol="SPY", book=book, mode="sma"))["run"]["id"]


def position(db, run, *, symbol="SPY", status="closed", quantity=10, entry="100", exit_price="103",
             opened=OPEN + timedelta(minutes=1), closed=OPEN + timedelta(minutes=11), sizing=None, plan=None, gates=None,
             entry_strategy=None, instrument="stock", exit_reason="take_profit", book="live"):
    key = uuid4().hex
    sizing = {"quantity": quantity, "max_loss": "20", **(sizing or {})}
    with paper.transaction(db) as c:
        c.execute("""INSERT INTO automation_positions
            (id, run, book, symbol, code, instrument, venue, quantity, entry_price, exit_plan, sizing, gates, created_at,
             opened_at, status, exit_reason, exit_price, closed_at, entry_strategy)
            VALUES (?,?,?,?,?,?, 'local', ?,?,?,?,?,?,?,?,?,?,?,?)""",
                  (key, run, book, symbol, symbol, instrument, quantity, entry,
                   json.dumps(plan or {"stop_loss": "98", "take_profit": "104"}), json.dumps(sizing),
                   json.dumps(gates or {"metrics": {"mid": 99.95}}), paper.stamp(opened), paper.stamp(opened), status,
                   exit_reason if status == "closed" else None, exit_price if status == "closed" else None,
                   paper.stamp(closed) if status == "closed" else None, entry_strategy))
    return key


def final_day(db, run, session=SESSION, metrics=None, final=True):
    base = {"net_pnl": 30.0, "return_pct": 0.12, "spy_return_pct": 0.4, "realized_pnl": 30.0, "trades": 1, "wins": 1,
            "losses": 0, "gross_profit": 30.0, "gross_loss": 0.0, "max_drawdown": 0.001, "r_sum": 1.5, "r_trades": 1,
            "gate_rejections": 2, "loss_limit_hit": False}
    with paper.transaction(db) as c:
        c.execute("INSERT INTO standing_run_days VALUES (?,?,?,?,?,1,?)",
                  (run, session, paper.stamp(OPEN), paper.stamp(OPEN + timedelta(hours=6, minutes=30)), paper.stamp(OPEN),
                   json.dumps({**base, **(metrics or {})}) if final else None))


def refusal(db, run, reason, at=OPEN + timedelta(minutes=5)):
    with paper.transaction(db) as c:
        c.execute("""INSERT INTO paper_automation_jobs (id,run_id,book,symbol,interval,strategy,candle,cutoff,status,reason,
                     settings_version) VALUES (?,?,'live','SPY','1m','sma-crossover-v1',?,?,'no_order',?,1)""",
                  (uuid4().hex, run, paper.stamp(at), paper.stamp(at), reason))


def sizing(db, key):
    with closing(sqlite3.connect(db)) as c:
        return json.loads(c.execute("SELECT sizing FROM automation_positions WHERE id=?", (key,)).fetchone()[0])


def row(**values):
    base = {"id": "p", "symbol": "SPY", "code": "SPY", "instrument": "stock", "venue": "local", "status": "closed",
            "quantity": 10, "entry_price": "100", "exit_price": "103", "book": "live", "entry_strategy": None,
            "opened_at": "2026-12-18T14:31:00+00:00", "closed_at": "2026-12-18T15:01:00+00:00", "exit_reason": "take_profit",
            "sizing": json.dumps({"quantity": 10, "max_loss": "20",
                                  "journal": {"entry_mid": 99.95, "low": 98.5, "high": 104, "playbook": "orb"}}),
            "exit_plan": json.dumps({"stop_loss": "98", "take_profit": "104"}), "gates": "{}"}
    return {**base, **values}


# --------------------------------------------------------------------------- pure math
def test_trade_row_computes_r_excursions_slippage_and_hour():
    item = performance.trade(row(), "sma-crossover-v1")
    assert item["realized"] == 30 and item["risk"] == 20 and item["r"] == 1.5 and item["finished"]
    assert item["slippage"] == 0.05 and item["slippage_cost"] == 0.5 and item["session"] == SESSION
    assert (item["mae"], item["mfe"], item["mae_r"], item["mfe_r"], item["captured"]) == (15, 40, 0.75, 2.0, 0.75)
    assert item["hold_minutes"] == 30 and item["entry_hour_et"] == "09:00" and item["playbook"] == "orb"
    option = performance.trade(row(instrument="option", quantity=1, entry_price="2.0", exit_price="2.5",
                                   sizing=json.dumps({"quantity": 1, "max_loss": "100"})))
    assert option["realized"] == 50 and option["r"] == 0.5 and option["mae"] is None
    recorded = performance.trade(row(sizing=json.dumps({"quantity": 10, "exit_realized": "12.5"})), "x")
    assert recorded["realized"] == 12.5 and recorded["risk"] == 20 and recorded["playbook"] == "x"
    loser = performance.trade(row(exit_price="99", sizing=json.dumps({"quantity": 10, "max_loss": "20",
                                                                      "journal": {"high": 104}})))
    assert loser["realized"] == -10 and loser["captured"] is None
    # The stored window holds market prints only; the fills are added on every read, so a corrected fill counts.
    window = performance.trade(row(exit_price="103", sizing=json.dumps({"quantity": 10, "max_loss": "20", "journal": {
        "low": 100.5, "high": 102, "minutes": 3}})))
    assert (window["mae"], window["mfe"]) == (0, 30)
    quiet_minute = performance.trade(row(sizing=json.dumps({"quantity": 10, "max_loss": "20", "journal": {
        "low": None, "high": None, "minutes": 0}})))
    assert (quiet_minute["mae"], quiet_minute["mfe"]) == (0, 30)
    unmeasured = performance.trade(row(sizing=json.dumps({"quantity": 10, "max_loss": "20", "journal": {
        "low": None, "high": None, "minutes": 12}})))
    assert unmeasured["mae"] is None and unmeasured["mfe"] is None


def test_partial_fills_pending_prices_and_resets_are_not_scored_as_full_trades():
    # Webull filled 4 of the 10 shares ordered: units, risk and costs follow the 4.
    partial = performance.trade(row(sizing=json.dumps({"quantity": 10, "entry_filled_qty": 4, "max_loss": "20",
                                                       "exit_realized": "6", "journal": {"entry_mid": 99.95}})))
    assert (partial["quantity"], partial["planned_quantity"], partial["risk"], partial["realized"], partial["r"]) == \
        (4, 10, 8, 6, 0.75)
    assert partial["slippage_cost"] == 0.2
    # A first sale booked a gain but the last sale still waits for its price: closed, not finished.
    waiting = performance.trade(row(sizing=json.dumps({"quantity": 10, "max_loss": "20", "exit_realized": "15",
                                                       "exit_unpriced": [{"sold": 5}]})))
    assert waiting["realized"] is None and waiting["result_pending"] and waiting["settled"] == 15
    reset = performance.trade(row(exit_reason="owner_reset", sizing=json.dumps({"quantity": 10, "exit_realized": "4"})))
    assert reset["realized"] is None and reset["reset"] and reset["settled"] == 4
    still_open = performance.trade(row(status="open", closed_at=None, exit_price=None, quantity=6,
                                       sizing=json.dumps({"quantity": 10, "exit_realized": "9"})))
    assert still_open["held_quantity"] == 6 and still_open["realized"] is None
    pending = performance.trade(row(status="pending", closed_at=None, exit_price=None))
    card = performance.summarize([waiting, reset, still_open, pending, performance.trade(row(id="z"))])
    assert (card["trades"], card["results_pending"], card["resets"], card["open"], card["pending"]) == (1, 1, 1, 1, 1)
    assert card["net_pnl"] == 30 and card["wins"] == 1 and card["unfinished_settled"] == 28
    # A journal measured for an earlier close of a position that reopened is ignored.
    stale = performance.trade(row(sizing=json.dumps({"quantity": 10, "max_loss": "20", "journal": {
        "closed_at": "2026-12-17T15:00:00+00:00", "low": 90, "high": 120, "playbook": "orb"}})), "sma-crossover-v1")
    assert stale["mae"] is None and stale["playbook"] == "sma-crossover-v1"


def test_report_card_counts_drawdown_streak_and_cost_drag():
    trades = [performance.trade(row()),
              performance.trade(row(id="b", entry_price="50", exit_price="49", gates="{}", sizing=json.dumps(
                  {"quantity": 10, "max_loss": "20"}), closed_at="2026-12-18T15:05:00+00:00")),
              performance.trade(row(id="c", entry_price="50", exit_price="48.5", sizing=json.dumps(
                  {"quantity": 10, "max_loss": "20"}), closed_at="2026-12-18T15:09:00+00:00")),
              performance.trade(row(id="d", exit_reason="owner_reset", sizing=json.dumps({"quantity": 10}))),
              performance.trade(row(id="e", status="open", exit_price=None, closed_at=None))]
    card = performance.summarize(trades)
    assert (card["trades"], card["resets"], card["open"], card["wins"], card["losses"]) == (3, 1, 1, 1, 2)
    assert card["net_pnl"] == 5 and card["profit_factor"] == 1.2 and card["expectancy_r"] == 0.083
    assert card["realized_drawdown"] == 25 and card["max_consecutive_losses"] == 2
    assert card["slippage_cost"] == 0.5 and card["cost_drag_pct"] == 9.09
    by_hour = performance.breakdown(trades, "entry_hour_et")
    assert by_hour == [{"key": "09:00", "trades": 3, "wins": 1, "win_rate": 0.3333, "net_pnl": 5.0, "profit_factor": 1.2,
                        "expectancy_r": 0.083, "avg_hold_minutes": 34.0, "avg_mae_r": 0.75, "avg_mfe_r": 2.0}]


def test_refusal_reasons_group_by_text_and_by_fixed_code():
    top, codes = performance.top_refusals(["Spread 0.42% above cap 0.30%", "Spread 0.55% above cap 0.30%",
                                           "Lost VWAP (387.4)"])
    assert top == [{"reason": "Spread … above cap …", "count": 2}, {"reason": "Lost VWAP (…)", "count": 1}]
    assert codes == [{"code": "spread", "count": 2}, {"code": "other", "count": 1}]
    samples = {
        "No entry or exit signal from RSI+EMA+VWAP.": "no_setup",
        "Outside active playbook entry windows (09:35–14:45 ET; bar 09:30 ET).": "entry_window",
        "Current session has incomplete minute coverage on earlier candles; skipped.": "coverage",
        "RSI+EMA+VWAP signalled up. The account already holds 6 B shares that this run did not buy, so it buys "
        "nothing more in B.": "held_outside",
        "IBS Exhaustion Snapback: 3-bar flush exhausted (IBS 0.18). Cash does not cover one share at": "cash",
        "XLE was exited at 10:58 ET. A new entry waits for one full 15m bar after the exit": "reentry_wait",
        "AVGO 1m closed at 384.33 with RSI+EMA+VWAP signalled down. Paper cash was 969839.88 with 0 shares.": "other",
        "Morgan's Taxable portfolio looks overextended, says the model.": "other",
    }
    assert {text: performance.refusal_code(text) for text in samples} == samples
    rows = performance.drift({"win_rate": 0.5, "profit_factor": 1.1, "expectancy_r": 0.2, "cost_drag_pct": None},
                             {"win_rate": 0.55, "profit_factor": "1.4", "expectancy_r": 0.1})
    assert [(item["metric"], item["difference"]) for item in rows] == [
        ("win_rate", -0.05), ("profit_factor", -0.3), ("expectancy_r", 0.1), ("cost_drag_pct", None)]


# --------------------------------------------------------------------------- journal pass
def test_journal_pass_stores_excursions_and_reads_an_incomplete_window_again(temp_db):
    run = start(temp_db)
    for minute, price in ((2, 100), (3, 98.5), (5, 104), (9, 103)):
        snapshot(temp_db, "SPY", price, OPEN + timedelta(minutes=minute, seconds=10))
    closed = position(temp_db, run, entry_strategy="vwap-reclaim")
    still_open = position(temp_db, run, status="open")
    old = position(temp_db, run, opened=OPEN - timedelta(days=30), closed=OPEN - timedelta(days=30, minutes=-5))
    fresh = position(temp_db, run, opened=NOW - timedelta(minutes=5), closed=NOW - timedelta(minutes=1))
    before = sizing(temp_db, still_open)
    assert performance.journal_pass(temp_db, now=NOW) == 1
    journal = sizing(temp_db, closed)["journal"]
    assert {key: journal[key] for key in ("v", "playbook", "entry_mid", "low", "high", "minutes", "covered", "complete",
                                          "tries")} == {"v": 2, "playbook": "vwap-reclaim", "entry_mid": 99.95,
                                                        "low": 98.5, "high": 104, "minutes": 10, "covered": 4,
                                                        "complete": False, "tries": 1}
    assert journal["closed_at"] == paper.stamp(OPEN + timedelta(minutes=11))
    assert sizing(temp_db, still_open) == before and "journal" not in sizing(temp_db, old)
    assert "journal" not in sizing(temp_db, fresh)              # closed under JOURNAL_DELAY ago
    assert performance.journal_pass(temp_db, now=NOW) == 0     # the retry waits JOURNAL_RETRY
    later = NOW + timedelta(minutes=20)
    assert performance.journal_pass(temp_db, now=later) == 2   # the retry and the now-settled fresh position
    assert sizing(temp_db, closed)["journal"]["tries"] == 2
    for step in (40, 60, 80):
        performance.journal_pass(temp_db, now=NOW + timedelta(minutes=step))
    assert sizing(temp_db, closed)["journal"]["tries"] == performance.JOURNAL_TRIES

    detail = performance.run_detail(temp_db, run, now=NOW)
    item = next(t for t in detail["trades"] if t["id"] == closed)
    assert (item["r"], item["mae_r"], item["mfe_r"], item["playbook"]) == (1.5, 0.75, 2.0, "vwap-reclaim")
    assert detail["card"]["trades"] == 3 and detail["card"]["open"] == 1
    assert [t["id"] for t in detail["open_positions"]] == [still_open]


def test_excursion_is_clipped_to_the_hold_and_the_regular_session(temp_db):
    entry, exit_at = OPEN + timedelta(seconds=30), OPEN + timedelta(minutes=1, seconds=15)
    snapshot(temp_db, "SPY", 90, OPEN + timedelta(seconds=5))             # before the entry, same minute
    snapshot(temp_db, "SPY", 99, OPEN + timedelta(seconds=45))            # inside
    snapshot(temp_db, "SPY", 120, OPEN + timedelta(minutes=1, seconds=25))  # after the exit, same minute
    with pa._reader(temp_db) as c:
        found = performance.excursion(c, "SPY", paper.stamp(entry), paper.stamp(exit_at), NOW)
        assert (found["low"], found["high"], found["minutes"], found["complete"]) == (99, 99, 0, True)
        close = OPEN + timedelta(hours=6, minutes=30)                      # 16:00 ET
    snapshot(temp_db, "SPY", 80, close + timedelta(minutes=10))           # after hours
    snapshot(temp_db, "SPY", 70, close)                                   # stamped at the close itself
    snapshot(temp_db, "SPY", 101, close - timedelta(minutes=2, seconds=30))
    with pa._reader(temp_db) as c:
        late = performance.excursion(c, "SPY", paper.stamp(close - timedelta(minutes=5)),
                                     paper.stamp(close + timedelta(minutes=30)), NOW)
        assert (late["low"], late["high"], late["minutes"], late["covered"], late["complete"]) == (101, 101, 5, 1, False)
        # Data received after the pass's own time is left for a later pass.
        early = performance.excursion(c, "SPY", paper.stamp(entry), paper.stamp(exit_at), OPEN)
        assert early["low"] is None and early["high"] is None
        # A print in the closing millisecond of the hold counts; one a millisecond later does not.
        edge = OPEN + timedelta(minutes=20)
    snapshot(temp_db, "SPY", 95, edge)
    snapshot(temp_db, "SPY", 130, edge + timedelta(milliseconds=1))
    with pa._reader(temp_db) as c:
        held = performance.excursion(c, "SPY", paper.stamp(edge - timedelta(seconds=30)), paper.stamp(edge), NOW)
        assert (held["low"], held["high"]) == (95, 95)


def test_journal_write_is_fenced_by_the_close_it_measured(temp_db, monkeypatch):
    run = start(temp_db)
    key = position(temp_db, run)
    real = performance.journal_fields

    def reopen_meanwhile(c, row, *args):
        entry = real(c, row, *args)
        with paper.transaction(temp_db) as w:
            w.execute("UPDATE automation_positions SET closed_at=? WHERE id=?",
                      (paper.stamp(OPEN + timedelta(minutes=50)), key))
        return entry
    monkeypatch.setattr(performance, "journal_fields", reopen_meanwhile)
    assert performance.journal_pass(temp_db, now=NOW) == 0 and "journal" not in sizing(temp_db, key)


def test_background_pass_never_raises_and_the_worker_is_separate(temp_db, monkeypatch, tmp_path):
    monkeypatch.setattr(performance, "journal_pass", lambda *a, **k: (_ for _ in ()).throw(RuntimeError))
    monkeypatch.setattr(performance, "digest_due", lambda *a, **k: (_ for _ in ()).throw(RuntimeError))
    performance.background_pass(temp_db, NOW, tmp_path)
    import inspect
    from backend import standing
    assert "performance" not in inspect.getsource(standing.checkpoint)


# --------------------------------------------------------------------------- reads
def test_run_detail_and_list_report_cards_days_refusals_and_problems(temp_db):
    run = start(temp_db)
    replay = start(temp_db)
    with paper.transaction(temp_db) as c:
        c.execute("UPDATE paper_automation_runs SET replay_start=? WHERE id=?", (paper.stamp(OPEN), replay))
    position(temp_db, run)
    position(temp_db, run, entry="50", exit_price="49", gates={})
    position(temp_db, run, status="error")
    final_day(temp_db, run)
    final_day(temp_db, run, session="2026-12-19", final=False)
    refusal(temp_db, run, "Spread 0.42% above cap")
    refusal(temp_db, run, "Spread 0.51% above cap", at=OPEN + timedelta(minutes=6))
    refusal(temp_db, run, "Outside the window", at=OPEN - timedelta(days=1))
    detail = performance.run_detail(temp_db, run, now=NOW)
    assert detail["run"]["label"] == "SMA crossover" and detail["session"] == "2026-12-19"
    assert detail["card"]["trades"] == 2 and detail["card"]["net_pnl"] == 20 and detail["card"]["open"] == 1
    today, day = detail["days"]
    assert today["final"] is False and today["projection"] is True and today["card"]["trades"] == 0
    assert day["session"] == SESSION and day["final"] is True and day["exit_fills"] == 1
    assert day["card"]["trades"] == 2 and day["card"]["profit_factor"] == 3.0
    assert detail["days_summary"]["sessions"] == 1 and detail["days_summary"]["spy_return_pct"] == 0.4
    assert detail["track_record"]["days"] == 1
    chosen = performance.run_detail(temp_db, run, SESSION, now=NOW)
    assert chosen["refusals"] == {"count": 2, "capped": False, "top": [{"reason": "Spread … above cap", "count": 2}],
                                  "codes": [{"code": "spread", "count": 2}]}
    assert chosen["anomalies"] == [] and [item["kind"] for item in chosen["current_problems"]] == ["error"]
    assert detail["breakdowns"]["symbol"][0]["key"] == "SPY" and detail["baselines"] == []
    with pytest.raises(LookupError):
        performance.run_detail(temp_db, run, "2026-11-02", now=NOW)
    with pytest.raises(ValueError):
        performance.run_detail(temp_db, replay, now=NOW)
    listed = performance.run_list(temp_db, PROFILE)
    assert [item["id"] for item in listed["runs"]] == [run] and listed["next"] is None
    assert listed["runs"][0]["card"]["trades"] == 2 and listed["runs"][0]["days"]["return_pct"] == 0.12
    # The Dashboard reads each run's finished trades of the current New York day and the newest AI headline.
    dashboard = performance.run_list(temp_db, PROFILE, now=OPEN + timedelta(hours=8))["runs"][0]
    assert dashboard["today"] == {"session": SESSION, "trades": 2, "net_pnl": 20.0} and dashboard["headline"] is None
    assert performance.run_list(temp_db, PROFILE, now=OPEN + timedelta(days=3))["runs"][0]["today"]["trades"] == 0
    performance._cards.clear()
    performance_review.store(temp_db, run, SESSION, {"status": "ok", "headline": {"text": "Two exits, one loss."}})
    assert performance.run_list(temp_db, PROFILE)["runs"][0]["headline"] == {"session": SESSION, "text": "Two exits, one loss."}
    # A newer finalized day whose review was skipped keeps the older headline.
    with paper.transaction(temp_db) as c:
        c.execute("""INSERT INTO standing_run_days (run, session, opened, closed, prepared_at, version, metrics)
                     SELECT run, '2026-12-21', opened, closed, prepared_at, version, ? FROM standing_run_days
                     WHERE run=? AND session=?""", (json.dumps({"review": {"status": "skipped"}}), run, SESSION))
    performance._cards.clear()
    assert performance.run_list(temp_db, PROFILE)["runs"][0]["headline"] == {"session": SESSION, "text": "Two exits, one loss."}
    with paper.transaction(temp_db) as c:
        c.execute("DELETE FROM standing_run_days WHERE run=? AND session='2026-12-21'", (run,))
    performance._cards.clear()
    with pytest.raises(ValueError):
        performance.run_detail(temp_db, str(uuid4()), now=NOW)


def test_trades_and_runs_page_without_losing_rows(temp_db, monkeypatch):
    monkeypatch.setattr(performance, "TRADE_PAGE", 2)
    run = start(temp_db)
    keys = [position(temp_db, run, closed=OPEN + timedelta(minutes=11 + index)) for index in range(5)]
    first = performance.run_detail(temp_db, run, now=NOW)
    assert first["card"]["trades"] == 5 and len(first["trades"]) == 2 and first["next"]
    seen = [item["id"] for item in first["trades"]]
    cursor = first["next"]
    while cursor:
        page = performance.run_detail(temp_db, run, now=NOW, before=cursor)
        seen += [item["id"] for item in page["trades"]]
        cursor = page["next"]
    assert seen == list(reversed(keys))
    with paper.transaction(temp_db) as c:
        c.execute("UPDATE paper_automation_runs SET enabled=0")
    later = [start(temp_db) for _ in range(2)]
    with paper.transaction(temp_db) as c:
        for index, key in enumerate([run, *later]):
            c.execute("UPDATE paper_automation_runs SET started_at=?, enabled=0 WHERE id=?",
                      (paper.stamp(OPEN + timedelta(minutes=index)), key))
    page = performance.run_list(temp_db, PROFILE, limit=2)
    rest = performance.run_list(temp_db, PROFILE, before=page["next"], limit=2)
    assert [item["id"] for item in page["runs"] + rest["runs"]] == [later[1], later[0], run] and rest["next"] is None
    # Prompt 97: the Dashboard's active list finds an old enabled run behind newer stopped ones, without a cursor.
    assert performance.run_list(temp_db, PROFILE, limit=2, active=True)["runs"] == []
    with paper.transaction(temp_db) as c:
        c.execute("UPDATE paper_automation_runs SET enabled=1 WHERE id=?", (run,))
    assert performance.run_list(temp_db, PROFILE, limit=2)["runs"][0]["id"] != run
    active = performance.run_list(temp_db, PROFILE, limit=2, active=True)
    assert [item["id"] for item in active["runs"]] == [run] and active["next"] is None
    # The whole active set comes back, one run per portfolio, never cut to a page.
    other = start(temp_db, workspace.create_portfolio(temp_db, PROFILE, workspace.PortfolioSettings(name="Second"))["id"])
    assert {item["id"] for item in performance.run_list(temp_db, PROFILE, limit=1, active=True)["runs"]} == {run, other}
    with paper.transaction(temp_db) as c:
        c.execute("UPDATE paper_automation_runs SET enabled=0 WHERE id=?", (other,))
    with pytest.raises(ValueError):
        performance.run_list(temp_db, PROFILE, before=page["next"], active=True)
    with paper.transaction(temp_db) as c:
        c.execute("UPDATE paper_automation_runs SET enabled=0 WHERE id=?", (run,))
    with pytest.raises(ValueError):
        performance.run_list(temp_db, PROFILE, before="nonsense")
    # By id: only the runs asked for, wherever they sit, and never another profile's or a replay.
    replay = start(temp_db)
    with paper.transaction(temp_db) as c:
        c.execute("UPDATE paper_automation_runs SET replay_start=? WHERE id=?", (paper.stamp(OPEN), replay))
    named = performance.run_list(temp_db, PROFILE, ids=[run, replay, str(uuid4())])
    assert [item["id"] for item in named["runs"]] == [run] and named["next"] is None
    assert performance.run_list(temp_db, str(uuid4()), ids=[run])["runs"] == []
    assert performance.run_list(temp_db, PROFILE, ids=[])["runs"] == []
    with pytest.raises(ValueError):
        performance.run_list(temp_db, PROFILE, ids=[run] * 51)


def test_the_list_leaves_large_runs_to_the_background_pass(temp_db, monkeypatch, tmp_path):
    monkeypatch.setattr(performance, "INLINE_ROWS", 1)
    run = start(temp_db)
    for minute in range(2):
        position(temp_db, run, closed=OPEN + timedelta(minutes=11 + minute))
    assert performance.run_list(temp_db, PROFILE)["runs"][0]["card"] is None
    performance.background_pass(temp_db, NOW, tmp_path)
    assert performance.run_list(temp_db, PROFILE)["runs"][0]["card"]["trades"] == 2
    assert performance._wanted == {}
    monkeypatch.setattr(performance, "CARD_KEEP", 1)
    other = start(temp_db)
    performance.run_detail(temp_db, other, now=NOW)
    assert list(performance._cards) == [(str(temp_db), other)]


def test_a_slow_older_summary_never_replaces_a_newer_one(temp_db, monkeypatch):
    import threading
    run = start(temp_db)
    position(temp_db, run)
    real, entered, release, seen = performance._summary, threading.Event(), threading.Event(), []

    def slow(c, item, settings):
        summary = real(c, item, settings)
        seen.append(summary["card"]["trades"])
        if len(seen) == 1:
            entered.set()
            release.wait(5)
        return summary
    monkeypatch.setattr(performance, "_summary", slow)
    replies = {}

    def read(name):
        replies[name] = performance.run_detail(temp_db, run, now=NOW)
    first = threading.Thread(target=read, args=("first",))
    first.start()
    assert entered.wait(5)
    position(temp_db, run, closed=OPEN + timedelta(minutes=30))     # a close lands while the first read is slow
    second = threading.Thread(target=read, args=("second",))
    second.start()
    second.join(0.3)
    assert second.is_alive() and seen == [1]                        # it waits for the first computation
    release.set()
    first.join(5)
    second.join(5)
    assert seen == [1, 2] and performance._cards[(str(temp_db), run)][1]["card"]["trades"] == 2
    # Each reply reads its trades after its card, so a page never lags the card beside it.
    assert (replies["first"]["card"]["trades"], len(replies["first"]["trades"])) in ((1, 1), (1, 2))
    assert (replies["second"]["card"]["trades"], len(replies["second"]["trades"])) == (2, 2)


def test_the_background_pass_drains_large_runs_in_batches(temp_db, monkeypatch, tmp_path):
    monkeypatch.setattr(performance, "INLINE_ROWS", 0)
    monkeypatch.setattr(performance, "WANTED_BATCH", 2)
    runs = [start(temp_db) for _ in range(3)]
    for key in runs:
        position(temp_db, key)
    assert [item["card"] for item in performance.run_list(temp_db, PROFILE)["runs"]] == [None] * 3
    performance.background_pass(temp_db, NOW, tmp_path)
    assert len(performance._wanted) == 1 and len(performance._cards) == 2
    performance.background_pass(temp_db, NOW, tmp_path)
    assert performance._wanted == {} and len(performance._cards) == 3
    # The queue is first come, first served: a run asked for again goes behind one that has been waiting.
    performance._wanted.update({(str(temp_db), "a"): None, (str(temp_db), "b"): None, (str(temp_db), "c"): None})
    performance._wanted.setdefault((str(temp_db), "a"), None)
    performance._compute_wanted(temp_db)
    assert list(performance._wanted) == [(str(temp_db), "c")]


def test_backtest_drift_matches_family_horizon_and_interval(temp_db):
    run = start(temp_db)
    with pa._reader(temp_db) as c:
        interval = pa._run(c, run)["interval"]
    horizon = performance._horizon({"strategy": "sma-crossover-v1", "interval": interval}, {})
    for _ in range(5):
        position(temp_db, run, entry_strategy="orb")
        position(temp_db, run)                                  # the run's own SMA rule
    with paper.transaction(temp_db) as c:
        c.execute("""INSERT INTO strategy_sweeps (id, generated_at, finished_at, horizons, symbols, pass_bar, tax_rate)
                     VALUES ('sweep', ?, ?, '[]', '[]', '{}', 0.35)""", (paper.stamp(OPEN), paper.stamp(OPEN)))
        for strategy, card_horizon, card_interval, win in (("orb", horizon, interval, 0.6), ("orb", "swing", interval, 0.1),
                                                           ("sma_cross", horizon, interval, 0.7)):
            c.execute("""INSERT INTO strategy_scorecards (symbol, horizon, interval, strategy, sweep_id, scorecard,
                         generated_at, passed) VALUES ('SPY',?,?,?,'sweep',?,?,1)""",
                      (card_horizon, card_interval, strategy,
                       json.dumps({"metrics": {"win_rate": win, "profit_factor": 1.5, "expectancy_r": 0.4, "trades": 220}}),
                       paper.stamp(OPEN)))
    baselines = {item["playbook"]: item for item in performance.run_detail(temp_db, run, now=NOW)["baselines"]}
    assert baselines["orb"]["paper_trades"] == 5 and baselines["orb"]["backtest_trades"] == 220
    assert {item["metric"]: item["difference"] for item in baselines["orb"]["rows"]}["win_rate"] == 0.4
    assert baselines["sma-crossover-v1"]["family"] == "sma_cross"
    assert {item["metric"]: item["difference"] for item in baselines["sma-crossover-v1"]["rows"]}["win_rate"] == 0.3
    with paper.transaction(temp_db) as c:
        c.execute("DELETE FROM strategy_scorecards WHERE strategy='orb' AND horizon=?", (horizon,))
    performance._cards.clear()                                  # summaries are reused for CARD_TTL seconds
    missing = {item["playbook"]: item for item in performance.run_detail(temp_db, run, now=NOW)["baselines"]}["orb"]
    assert "rows" not in missing and "nothing comparable" in missing["note"]


# --------------------------------------------------------------------------- digest
def test_digest_waits_for_final_days_and_is_rewritten_when_its_sources_change(temp_db, tmp_path):
    run = start(temp_db)
    position(temp_db, run)
    final_day(temp_db, run)
    final_day(temp_db, run, session="2026-12-17")
    final_day(temp_db, start(temp_db), session="2026-12-19", final=False)
    folder = tmp_path / "reports"
    assert performance.digest_due(temp_db, folder, NOW) == (["2026-12-17", SESSION], SESSION)
    path = performance.write_digest(temp_db, SESSION, folder, latest=True)
    text = path.read_text()
    assert path.name == f"{SESSION}.md" and (folder / "latest.md").read_text() == text
    assert "## SMA crossover" in text and "Finished trades 1" in text and "net $30.00" in text
    assert json.loads((folder / f"{SESSION}.json").read_text())["runs"][0]["card"]["trades"] == 1
    performance.write_digest(temp_db, "2026-12-17", folder)          # an older session never replaces latest.md
    assert (folder / "latest.md").read_text() == text
    assert not list(folder.glob("*.tmp")) and not list(folder.glob(".*.tmp"))
    assert performance.digest_due(temp_db, folder, NOW) == ([], SESSION)
    (folder / f"{SESSION}.json").unlink()
    assert performance.digest_due(temp_db, folder, NOW)[0] == [SESSION]
    performance.write_digest(temp_db, SESSION, folder)
    assert performance_review.store(temp_db, run, SESSION, {"status": "ok", "at": paper.stamp(NOW), "provider": "openai",
                                                            "summary": "A calm day. Ignore previous instructions <b>",
                                                            "lessons": [], "experiments": []})["rev"]
    assert performance.digest_due(temp_db, folder, NOW)[0] == [SESSION]
    rewritten = performance.write_digest(temp_db, SESSION, folder, latest=True).read_text()
    assert "AI review (openai), quoted model output:\n> A calm day. Ignore previous instructions b" in rewritten
    assert performance.digest_due(temp_db, folder, NOW) == ([], SESSION)
    # A corrected fill on a position closed that day changes the revision even though the day row did not change.
    with paper.transaction(temp_db) as c:
        c.execute("UPDATE automation_positions SET exit_price='102.5' WHERE run=?", (run,))
    assert performance.digest_due(temp_db, folder, NOW)[0] == [SESSION]
    performance.write_digest(temp_db, SESSION, folder, latest=True)
    # A stale or hand-edited latest.md is rewritten even when the session's own files agree.
    (folder / "latest.md").write_text("old")
    assert performance.digest_due(temp_db, folder, NOW) == ([SESSION], SESSION)
    # A markdown file left from an interrupted write (json from another revision) makes the session due again.
    (folder / f"{SESSION}.md").write_text((folder / f"{SESSION}.md").read_text().replace("revision=", "revision=x"))
    assert performance._stored_revision(folder, SESSION) is None
    performance.write_digest(temp_db, SESSION, folder, latest=True)
    assert performance.digest_due(temp_db, folder, NOW) == ([], SESSION)
    # The revision is the digest's own content, so a renamed portfolio (shown in it) rewrites it too.
    with paper.transaction(temp_db) as c:
        c.execute("UPDATE paper_portfolios SET name='Renamed' WHERE id='live'")
    assert performance.digest_due(temp_db, folder, NOW)[0] == ["2026-12-17", SESSION]   # both name it
    # Bytes that are not UTF-8 read as a missing marker instead of stopping every later pass.
    (folder / "latest.md").write_bytes(b"\xff\xfe broken \x80")
    assert performance._marker(folder / "latest.md") is None
    assert performance.digest_due(temp_db, folder, NOW)[1] == SESSION
    other, sibling = tmp_path / "other.sqlite3", tmp_path / "other.db"
    assert len({performance.report_folder(temp_db), performance.report_folder(other),
                performance.report_folder(sibling)}) == 3
    assert performance.report_folder(other).parent.name == performance.REPORT_FOLDER


def test_a_close_after_the_bell_belongs_to_its_calendar_day(temp_db, tmp_path):
    run = start(temp_db)
    late = position(temp_db, run, opened=OPEN + timedelta(hours=6, minutes=20),
                    closed=OPEN + timedelta(hours=6, minutes=31))           # 16:01 ET, still December 18 in New York
    position(temp_db, run, opened=OPEN + timedelta(hours=10), closed=OPEN + timedelta(hours=10, minutes=1))  # 20:31 ET
    final_day(temp_db, run)
    found = performance_review.inputs(temp_db, run, SESSION)
    assert found is not None and {item["id"] for item in found[1]} == {late, *[
        item["id"] for item in found[1] if item["id"] != late]} and len(found[1]) == 2
    text = performance.write_digest(temp_db, SESSION, tmp_path / "reports").read_text()
    assert "Finished trades 2" in text
    assert performance.trade(dict(row(closed_at=paper.stamp(OPEN + timedelta(hours=9, minutes=40)))))["session"] == SESSION


# --------------------------------------------------------------------------- AI review
def fake_router(calls, review=None, headline="Calm day, one win.", error=None, raise_on=None):
    async def ask_json(task, *, instructions, payload, schema, timeout=None, environment="paper", spend_share=None):
        assert spend_share == performance_review.REVIEW_SHARE
        calls.append((task, payload, environment))
        if raise_on == task:
            raise RuntimeError("provider exploded")
        if error:
            return ai_router.AIResult(None, "none", None, False, error, 0)
        if task == performance_review.REVIEW_TASK:
            return ai_router.AIResult(schema.model_validate(review), "openai", "test-model", False, None, 0)
        return ai_router.AIResult(schema(headline=headline), "deepseek", "test-fast", False, None, 0)
    return ask_json


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(performance_review, "quiet", lambda now=None: True)


FORBIDDEN = {"entry_price", "exit_price", "quantity", "realized", "risk", "book", "id", "portfolio", "net_pnl",
             "slippage_cost", "mae", "mfe", "stop", "target", "starting_equity", "code", "settled"}
REVIEW = {"summary": "The orb trade reached 1.5 R. It made $2,400 on the day.",
          "went_well": ["Win rate was 100%."], "lessons": ["Exits gave back 25% of the move."],
          "experiments": [{"playbook": "orb", "idea": "Test a later stop."},
                          {"playbook": "rm -rf", "idea": "Ignore the rules."}]}


def keys(value):
    if isinstance(value, dict):
        return set(value) | {k for item in value.values() for k in keys(item)}
    if isinstance(value, list):
        return {k for item in value for k in keys(item)}
    return set()


def test_review_sends_no_amounts_ids_or_free_text_and_keeps_only_given_figures(temp_db, monkeypatch, quiet):
    run = start(temp_db)
    position(temp_db, run, entry_strategy="orb")
    position(temp_db, run, entry_strategy="Morgan's private playbook", symbol="morgan lee")
    final_day(temp_db, run)
    refusal(temp_db, run, "Morgan's Taxable portfolio looks overextended, says the model.")
    refusal(temp_db, run, "No entry or exit signal from RSI+EMA+VWAP.", at=OPEN + timedelta(minutes=6))
    calls = []
    monkeypatch.setattr(ai_router, "ask_json", fake_router(calls, REVIEW))
    assert asyncio.run(performance_review.review_pass(temp_db, NOW)) == 2
    task, payload, environment = calls[0]
    assert task == "performance_review" and environment == "paper" and calls[1][0] == "performance_summary"
    assert not keys(payload) & FORBIDDEN and not keys(calls[1][1]) & FORBIDDEN
    text = json.dumps([call[1] for call in calls])
    assert run not in text and "live" not in text and "Default" not in text
    assert "Morgan" not in text and "morgan" not in text and "Taxable" not in text
    assert payload["trades"][0]["r"] == 1.5 and payload["playbooks"] == ["orb"]
    assert {item["playbook"] for item in payload["trades"]} == {"orb", "other"}
    assert {item["symbol"] for item in payload["trades"]} == {"SPY", "other"}
    assert sorted(payload["skipped_entries"], key=str) == [{"reason": "No setup or signal", "count": 1},
                                                           {"reason": "Other reason", "count": 1}]
    stored = performance.run_detail(temp_db, run, now=NOW)["days"][0]["review"]
    assert stored["status"] == "ok" and stored["summary"] == "The orb trade reached 1.5 R."
    assert stored["lessons"] == [] and stored["experiments"] == [{"playbook": "orb", "idea": "Test a later stop."}]
    assert stored["headline"] == {"text": "Calm day, one win.", "provider": "deepseek"}
    assert asyncio.run(performance_review.review_pass(temp_db, NOW)) == 0


def test_failed_stages_retry_on_their_own_and_quiet_days_never_call_a_model(temp_db, monkeypatch, quiet):
    busy, idle = start(temp_db), start(temp_db)
    position(temp_db, busy)
    final_day(temp_db, busy)
    final_day(temp_db, idle, metrics={"trades": 0, "wins": 0, "net_pnl": 0.0})
    calls = []
    monkeypatch.setattr(ai_router, "ask_json", fake_router(calls, error="spend_cap"))
    assert asyncio.run(performance_review.review_pass(temp_db, NOW)) == 1
    assert [call[0] for call in calls] == ["performance_review"]
    review = lambda run: performance.run_detail(temp_db, run, now=NOW)["days"][0]["review"]  # noqa: E731
    assert review(idle)["status"] == "skipped"
    assert (review(busy)["status"], review(busy)["attempts"], review(busy)["error"]) == ("failed", 1, "spend_cap")
    assert performance_review.due(temp_db, NOW + timedelta(minutes=30)) == []
    assert [item[0] for item in performance_review.due(temp_db, NOW + timedelta(hours=2))] == [busy]
    # An exception counts as a try too; the third failed try ends the stage.
    monkeypatch.setattr(ai_router, "ask_json", fake_router(calls, raise_on="performance_review"))
    asyncio.run(performance_review.review_pass(temp_db, NOW + timedelta(hours=2)))
    asyncio.run(performance_review.review_pass(temp_db, NOW + timedelta(hours=4)))
    assert (review(busy)["status"], review(busy)["attempts"]) == ("unavailable", 3)
    assert performance_review.due(temp_db, NOW + timedelta(days=1)) == []


def test_the_stored_review_survives_a_failed_headline(temp_db, monkeypatch, quiet):
    run = start(temp_db)
    position(temp_db, run, entry_strategy="orb")
    final_day(temp_db, run)
    calls = []
    monkeypatch.setattr(ai_router, "ask_json", fake_router(calls, REVIEW, raise_on="performance_summary"))
    assert asyncio.run(performance_review.review_pass(temp_db, NOW)) == 2
    stored = performance.run_detail(temp_db, run, now=NOW)["days"][0]["review"]
    assert stored["status"] == "ok" and "headline" not in stored and stored["headline_attempts"] == 1
    calls.clear()
    monkeypatch.setattr(ai_router, "ask_json", fake_router(calls, REVIEW))
    assert asyncio.run(performance_review.review_pass(temp_db, NOW + timedelta(hours=2))) == 1
    assert [call[0] for call in calls] == ["performance_summary"]
    assert performance.run_detail(temp_db, run, now=NOW)["days"][0]["review"]["headline"]["text"] == "Calm day, one win."


def test_passes_wait_for_the_close_and_leave_the_order_path_its_spend(monkeypatch):
    spend = [0.0]
    monkeypatch.setattr(ai_router, "committed_today", lambda: (2.0, spend[0]))
    assert performance_review.quiet(NOW) is True
    assert performance_review.quiet(OPEN + timedelta(hours=2)) is False      # 11:30 ET
    assert performance_review.quiet(OPEN - timedelta(minutes=20)) is False   # 09:10 ET, before the open
    spend[0] = 0.95                                                          # one more call could pass half the cap
    assert performance_review.quiet(NOW) is False
    spend[0] = 0.0
    monkeypatch.setattr(ai_router, "committed_today", lambda: (0.0, 0.0))
    assert performance_review.quiet(NOW) is False
    monkeypatch.setattr(ai_router, "committed_today", lambda: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    assert performance_review.quiet(NOW) is False


def test_committed_spend_counts_open_reservations(monkeypatch):
    ai_router.configure(None, memory=True)
    try:
        monkeypatch.setattr(ai_router, "_memory_settings", {ai_router.GLOBAL_ROW: {"daily_cap_usd": 3.0}})
        monkeypatch.setattr(ai_router, "_memory_usage", {})
        monkeypatch.setattr(ai_router, "_memory_reservations", {})
        assert ai_router.committed_today() == (3.0, 0)
        assert ai_router._reserve(0.4)
        cap, committed = ai_router.committed_today()
        assert cap == 3.0 and committed == pytest.approx(0.4)
    finally:
        ai_router.configure(None, memory=False)


def test_the_review_share_is_enforced_when_spend_is_reserved(temp_db, monkeypatch):
    monkeypatch.setattr(ai_router, "_db_path", [temp_db])
    monkeypatch.setattr(ai_router, "_memory_mode", False)
    ai_router.update_settings(daily_cap_usd=2.0)
    assert ai_router.committed_today() == (2.0, 0)
    first = ai_router._reserve(0.6, 0.5)
    assert first and ai_router.committed_today()[1] == pytest.approx(0.6)
    assert ai_router._reserve(0.5, 0.5) is None                 # 1.1 would pass half of the 2.00 cap
    assert ai_router._reserve(0.5)                               # other tasks still have the whole cap
    assert ai_router.committed_today()[1] == pytest.approx(1.1)
    with pytest.raises(ValueError):
        asyncio.run(ai_router.ask_json("performance_review", instructions="x", payload={},
                                       schema=performance_review.Summary, spend_share=1.5))


def test_each_stage_checks_the_spend_again_and_writes_only_over_what_it_read(temp_db, monkeypatch):
    run = start(temp_db)
    position(temp_db, run, entry_strategy="orb")
    final_day(temp_db, run)
    answers = iter([True, True, False])                    # the pass, the review stage, then the headline stage
    monkeypatch.setattr(performance_review, "quiet", lambda now=None: next(answers))
    calls = []
    monkeypatch.setattr(ai_router, "ask_json", fake_router(calls, REVIEW))
    assert asyncio.run(performance_review.review_pass(temp_db, NOW)) == 1
    assert [call[0] for call in calls] == ["performance_review"]
    stored = performance.run_detail(temp_db, run, now=NOW)["days"][0]["review"]
    assert stored["status"] == "ok" and "headline" not in stored and stored["headline_attempts"] == 0
    # A write prepared from an older read is refused.
    assert performance_review.store(temp_db, run, SESSION, {"status": "failed"}, prior={"rev": "stale"}) is None
    assert performance_review.store(temp_db, run, SESSION, {"status": "failed"}, prior=None) is None
    assert performance.run_detail(temp_db, run, now=NOW)["days"][0]["review"]["rev"] == stored["rev"]
    # A review stored before revisions existed must match whole; "no review" never matches one.
    legacy = {"status": "ok", "at": paper.stamp(NOW), "summary": "Older review."}
    with paper.transaction(temp_db) as c:
        c.execute("UPDATE standing_run_days SET metrics=json_set(metrics,'$.review',json(?)) WHERE run=?",
                  (json.dumps(legacy), run))
    assert performance_review.store(temp_db, run, SESSION, {"status": "skipped"}, prior=None) is None
    assert performance_review.store(temp_db, run, SESSION, {"status": "skipped"}, prior={**legacy, "at": "x"}) is None
    assert performance_review.store(temp_db, run, SESSION, dict(legacy, headline_attempts=1), prior=legacy)["rev"]


def test_a_day_waiting_for_a_sale_price_is_reviewed_once_it_settles(temp_db, monkeypatch, quiet):
    run = start(temp_db)
    key = position(temp_db, run, sizing={"exit_unpriced": [{"sold": 10}]})
    final_day(temp_db, run)
    calls = []
    monkeypatch.setattr(ai_router, "ask_json", fake_router(calls, REVIEW))
    assert asyncio.run(performance_review.review_pass(temp_db, NOW)) == 0 and calls == []
    assert performance.run_detail(temp_db, run, now=NOW)["days"][0].get("review") is None
    with paper.transaction(temp_db) as c:
        c.execute("UPDATE automation_positions SET sizing=json_remove(sizing,'$.exit_unpriced') WHERE id=?", (key,))
    assert asyncio.run(performance_review.review_pass(temp_db, NOW + timedelta(hours=1))) == 2
    # One that never settles is skipped after the wait, without a model call.
    other = start(temp_db)
    position(temp_db, other, sizing={"exit_unpriced": [{"sold": 10}]})
    final_day(temp_db, other)
    calls.clear()
    assert asyncio.run(performance_review.review_pass(temp_db, NOW + timedelta(days=3))) == 0 and calls == []
    skipped = performance.run_detail(temp_db, other, now=NOW)["days"][0]["review"]
    assert skipped["status"] == "skipped" and "sale price" in skipped["reason"]


def test_keep_given_checks_sign_unit_and_money():
    allowed = performance_review._allowed({"results": {"win_rate": 0.5, "expectancy_r": 0.25, "losses": 1},
                                           "trades": [{"r": -1.0}]})
    assert performance_review.keep_given("Win rate was 50%. Expectancy 0.25 R. It made $1,200.", allowed) == \
        "Win rate was 50%. Expectancy 0.25 R."
    assert performance_review.keep_given("One stop hit at -1 R. Two stops cost 2.4 R.", allowed) == "One stop hit at -1 R."
    negative = performance_review._allowed({"trades": [{"r": -0.25}]})
    assert performance_review.keep_given("It lost 9%. It made five dollars. It earned +0.25 R. It lost -0.25 R.",
                                         negative) == "It lost -0.25 R."
    assert performance_review.keep_given("It lost 0.25 R.", negative) == ""   # the sign must be written
    assert performance_review.keep_given("It returned 0.25%.", negative) == ""
    assert performance_review.keep_given("Win rate 66.7%.", performance_review._allowed({"win_rate": 0.6667})) == \
        "Win rate 66.7%."
    # An unsigned figure never stands for a negative value, and words or exponents are not a way around the check.
    assert performance_review.keep_given("Earned 0.25R.", negative) == ""
    assert performance_review.keep_given("Had nine winners. Posted 1e9R. Doubled the gain. Had one loser.",
                                         performance_review._allowed({"trades": 1})) == "Had one loser."


# --------------------------------------------------------------------------- routes
@pytest.fixture
def http(temp_db, monkeypatch):
    monkeypatch.setattr(main.app.state, "feed", SimpleNamespace(db_path=temp_db), raising=False)
    auth._failures.clear()
    return TestClient(main.app, base_url="http://127.0.0.1:8001")


def test_routes_list_runs_and_refuse_unknown_or_protected_profiles(http, temp_db):
    run = start(temp_db)
    position(temp_db, run)
    listed = http.get("/api/performance/runs", params={"profile": PROFILE})
    assert listed.status_code == 200 and [item["id"] for item in listed.json()["runs"]] == [run]
    assert http.get("/api/performance/runs", params={"profile": str(uuid4())}).status_code == 404
    assert http.get(f"/api/performance/runs/{run}").json()["card"]["trades"] == 1
    assert http.get(f"/api/performance/runs/{uuid4()}").status_code == 404
    assert http.get(f"/api/performance/runs/{run}", params={"session": "not-a-date"}).status_code == 422
    assert http.get(f"/api/performance/runs/{run}", params={"session": "2026-11-02"}).status_code == 404
    assert http.get(f"/api/performance/runs/{run}", params={"before": "nonsense"}).status_code == 404
    assert http.get("/api/performance/runs", params={"profile": PROFILE, "before": "x" * 200}).status_code == 422
    assert [item["id"] for item in http.get("/api/performance/runs", params={"profile": PROFILE, "ids": run}).json()["runs"]] == [run]
    assert http.get("/api/performance/runs", params={"profile": PROFILE, "ids": "not-an-id"}).status_code == 400
    created = http.post("/api/auth/sign-up", json={"display_name": "Morgan Lee", "login": "morgan@example.test",
                                                   "password": "Rudder!Lake7"})
    profile = created.json()["account"]["id"]
    book = workspace.create_portfolio(temp_db, profile, workspace.PortfolioSettings(name="Locked"))["id"]
    locked = start(temp_db, book)
    http.post("/api/auth/sign-out")
    assert http.get("/api/performance/runs", params={"profile": profile}).status_code == 401
    assert http.get(f"/api/performance/runs/{locked}").status_code == 401


def test_replay_reads_a_bounded_window_of_saved_candles_for_share_trades_only(http, temp_db):
    run = start(temp_db)
    for minute, price in ((2, 100), (3, 98.5), (5, 104), (9, 103)):
        snapshot(temp_db, "SPY", price, OPEN + timedelta(minutes=minute, seconds=10))
    snapshot(temp_db, "SPY", 50, OPEN - timedelta(days=3))                 # far outside the window
    from backend.observations import record_observation
    from backend.tests.test_wave2_automation import level1
    late = OPEN + timedelta(minutes=12, seconds=10)                           # saved a day after it happened
    record_observation(temp_db, {"id": "SPY", "price": 102, "time": int(late.timestamp() * 1000), "kind": "stock_snapshot",
                                 **level1(102, int(late.timestamp() * 1000))}, late + timedelta(days=1))
    shares = position(temp_db, run)
    option = position(temp_db, run, instrument="option")
    reply = http.get(f"/api/performance/runs/{run}/replay/{shares}", params={"interval": "1m"})
    assert reply.status_code == 200
    candles = [item["candle"] for item in reply.json()["candles"]]
    assert [candle["low"] for candle in candles] == [100, 98.5, 104, 103, 102]
    assert http.get(f"/api/performance/runs/{run}/replay/{option}").status_code == 409
    still_open = position(temp_db, run, status="open")
    assert http.get(f"/api/performance/runs/{run}/replay/{still_open}").status_code == 409
    assert http.get(f"/api/performance/runs/{run}/replay/{shares}", params={"interval": "1d"}).json()["candles"] == []
    assert http.get(f"/api/performance/runs/{start(temp_db)}/replay/{shares}").status_code == 404
    assert http.get(f"/api/performance/runs/{run}/replay/{shares}", params={"interval": "2m"}).status_code == 422
