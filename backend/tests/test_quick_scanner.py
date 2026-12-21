"""Quick scanner coverage with synthetic bars, a temporary database and a mocked labeler."""

import asyncio
from datetime import UTC, datetime, timedelta
import json

import pytest

from backend import ai_router, history, quick_scanner
from backend.paper import transaction
from backend.workspace import DEFAULT_PROFILE_ID


def seeded_market(db):
    opened = datetime(2026, 12, 17, 14, 30, tzinfo=UTC)
    bars = []
    for symbol in ("SPY", "NVDA"):
        for day in range(2):
            for minute in range(0, 100, 5):
                moment = opened + timedelta(days=day, minutes=minute)
                price = 100 if day == 0 else 102 + minute / (20 if symbol == "SPY" else 10)
                bars.append(dict(symbol=symbol, interval="5m", ts_ms=int(moment.timestamp()*1000),
                                 source="schwab", open=price, high=price+1, low=price-1, close=price+0.5,
                                 volume=1000 if day == 0 else 2600, session="regular", adjusted=True))
    history.upsert_bars(db, bars)
    return opened + timedelta(days=1, minutes=100)


def test_scan_shortlists_and_keeps_python_statistics(temp_db, monkeypatch):
    calls = []
    async def label(task, **args):
        calls.append(args["payload"])
        rows = [quick_scanner.Label(symbol=symbol, attention=0.8, regime="trend", catalyst=False,
                                    reason="Trend and volume align.", strategy="made_up")
                for symbol in ("NVDA", "UNKNOWN")]
        return ai_router.AIResult(quick_scanner.Labels(tickers=rows), "deepseek", "fixture", False, None, 0)
    monkeypatch.setattr(ai_router, "ask_json", label)
    now = seeded_market(temp_db)
    run = asyncio.run(quick_scanner.scan(temp_db, DEFAULT_PROFILE_ID, now=now))
    assert run["status"] == "complete"
    assert {row["symbol"] for row in run["rows"]} == {"SPY", "NVDA"}
    assert len(calls) == 1 and len(calls[0]["tickers"]) == 2
    latest = quick_scanner.latest_scan("NVDA", db=temp_db)
    assert latest["label"]["strategy"] == "unknown" and latest["label"]["attention"] == 0.8
    assert latest["relative_volume"] == 2.6 and latest["relative_strength_pct"] > 0
    assert latest["atr_pct"] > 0 and latest["gap_pct"] > 1 and latest["rsi"] is not None
    with pytest.raises(quick_scanner.ScanUnavailable, match="recently"):
        asyncio.run(quick_scanner.scan(temp_db, DEFAULT_PROFILE_ID, manual=True, now=now + timedelta(seconds=10)))


def test_scanner_respects_calendar_config_and_deterministic_fallback(temp_db, monkeypatch):
    async def capped(task, **args):
        return ai_router.AIResult(None, "none", None, False, "daily_cap", 0)
    monkeypatch.setattr(ai_router, "ask_json", capped)
    monkeypatch.setenv("BULLWARD_SCANNER_MINUTES", "60")
    assert quick_scanner.settings(temp_db)["minutes"] == 30
    quick_scanner.update_settings(temp_db, None, 5)
    assert quick_scanner.settings(temp_db)["calls_per_hour"] == 36
    now = seeded_market(temp_db)
    with pytest.raises(quick_scanner.ScanUnavailable, match="closed"):
        asyncio.run(quick_scanner.scan(temp_db, DEFAULT_PROFILE_ID, now=now + timedelta(days=1)))
    run = asyncio.run(quick_scanner.scan(temp_db, DEFAULT_PROFILE_ID, now=now))
    assert run["status"] == "deterministic"
    assert all(row["label"] is None for row in run["rows"])
    with transaction(temp_db) as db:
        assert db.execute("SELECT count(*) FROM paper_orders").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM paper_automation_runs").fetchone()[0] == 0
        for _ in range(quick_scanner.HISTORY_LIMIT + 10):
            db.execute("INSERT INTO quick_scan_runs(profile,started_at,status) VALUES (?,?,?)",
                       (DEFAULT_PROFILE_ID, now.isoformat(), "complete"))
    asyncio.run(quick_scanner.scan(temp_db, DEFAULT_PROFILE_ID, now=now + timedelta(minutes=5)))
    with transaction(temp_db) as db:
        assert db.execute("SELECT count(*) FROM quick_scan_runs").fetchone()[0] == quick_scanner.HISTORY_LIMIT
    quick_scanner.update_settings(temp_db, False, None)
    with pytest.raises(quick_scanner.ScanUnavailable, match="disabled"):
        asyncio.run(quick_scanner.scan(temp_db, DEFAULT_PROFILE_ID, manual=True, now=now))


def test_universe_caps_and_deduplicates_profile_watchlists(temp_db):
    with transaction(temp_db) as db:
        db.execute("INSERT INTO watchlists VALUES (?,?,?,?,?)", (
            "list", DEFAULT_PROFILE_ID, "Fixture", None,
            json.dumps([{"symbol": "SPY"}, *({"symbol": f"T{i}"} for i in range(100))])))
        symbols = quick_scanner._universe(db, DEFAULT_PROFILE_ID)
    assert len(symbols) == len(set(symbols)) == 40
    assert all(symbol in symbols for symbol in quick_scanner.UNIVERSE)


def test_membership_scan_scope_and_hysteresis(temp_db, monkeypatch):
    from uuid import uuid4

    from backend import paper_automation, run_handoff, scanner_membership, strategy_selection
    from backend.workspace import PortfolioSettings, _add_portfolio

    now = seeded_market(temp_db)
    secondary, other_book, other_profile = (str(uuid4()) for _ in range(3))
    with transaction(temp_db) as db:
        db.execute("INSERT INTO workstation_profiles VALUES (?, 'Other', 'O', '')", (other_profile,))
        _add_portfolio(db, DEFAULT_PROFILE_ID, PortfolioSettings(name="Second"), secondary)
        _add_portfolio(db, other_profile, PortfolioSettings(name="Other"), other_book)
    runs = [
        paper_automation.start_automation(temp_db, paper_automation.AutomationStart(
            book=book, symbol="SPY", symbols=["SPY", "MSFT"], scanner=True,
        ))["run"]["id"] for book in ("live", secondary, other_book)
    ]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now - timedelta(seconds=1)

    monkeypatch.setattr(scanner_membership, "datetime", Clock)
    with pytest.raises(LookupError):
        scanner_membership.update(temp_db, DEFAULT_PROFILE_ID, other_book, runs[2], True)
    with pytest.raises(ValueError, match="changed"):
        scanner_membership.update(temp_db, DEFAULT_PROFILE_ID, "live", runs[1], True)
    for profile, book, run in ((DEFAULT_PROFILE_ID, "live", runs[0]), (other_profile, other_book, runs[2])):
        assert scanner_membership.update(temp_db, profile, book, run, True)["enabled"]

    scores = {"NVDA": 5, "SPY": 0, "MSFT": 0}

    def statistics(db, profile, time):
        return [dict(symbol=symbol, bar_time=(time - timedelta(minutes=5)).isoformat(), score=score, rsi=52,
                     label=None, signals={}) for symbol, score in scores.items()]

    async def label(task, **args):
        output = quick_scanner.Labels(tickers=[
            quick_scanner.Label(symbol=symbol, attention=0.9, regime="trend", catalyst=False,
                                reason="Trend and volume align.", strategy="sma")
            for symbol in ("NVDA", "INVALID")
        ])
        return ai_router.AIResult(output, "deepseek", "fixture", False, None, 0)

    monkeypatch.setattr(quick_scanner, "_statistics_for_profile", statistics)
    monkeypatch.setattr(ai_router, "ask_json", label)

    def scan(minute, *, manual=False):
        return asyncio.run(quick_scanner.scan(temp_db, DEFAULT_PROFILE_ID, manual=manual,
                                              now=now + timedelta(minutes=minute)))

    def state():
        with transaction(temp_db) as db:
            return scanner_membership.portfolio_state(db, DEFAULT_PROFILE_ID, "live")

    scan(0)
    assert strategy_selection._scanner_stats(temp_db, "live", "NVDA", now) == {"rsi": 52}
    assert strategy_selection._scanner_stats(temp_db, other_book, "NVDA", now) is None
    assert strategy_selection._scanner_stats(temp_db, "live", "NVDA", now + timedelta(minutes=15)) is None
    assert state()["managed_symbols"] == []
    with transaction(temp_db) as db:
        db.execute("UPDATE paper_automation_runs SET paused_at=? WHERE id=?", (now.isoformat(), runs[0]))
    scan(3, manual=True)
    assert state()["managed_symbols"] == []
    with transaction(temp_db) as db:
        db.execute("UPDATE paper_automation_runs SET paused_at=NULL WHERE id=?", (runs[0],))
    scan(5, manual=True)
    assert state()["managed_symbols"] == ["NVDA"]
    active = paper_automation.automation_state(temp_db, runs[0])
    assert {row["symbol"] for row in active["symbols"] if row["scanner_managed"]} == {"NVDA"}
    with transaction(temp_db) as db:
        assert strategy_selection._same_session(db, {"id": runs[0]}, "NVDA")
        assert run_handoff.settings(db, "live")["symbols"] == ["SPY", "MSFT"]
        assert [tuple(row) for row in db.execute("SELECT run, ticker FROM run_symbols WHERE ticker='NVDA'")] == [
            (runs[0], "NVDA"),
        ]
        db.execute("INSERT INTO paper_positions VALUES ('live','NVDA',1,'50')")
    scores["NVDA"] = 1
    for minute in (10, 15, 20):
        scan(minute)
    assert state()["managed_symbols"] == ["NVDA"]
    with transaction(temp_db) as db:
        db.execute("DELETE FROM paper_positions WHERE symbol='NVDA'")
        from backend.paper import submit_order
        pending = submit_order(db, "live", "NVDA", "buy", "manual", 1, None)
    scan(25)
    assert state()["managed_symbols"] == ["NVDA"]
    with transaction(temp_db) as db:
        db.execute("UPDATE paper_orders SET status='rejected' WHERE id=?", (pending["id"],))
    scan(30)
    assert state()["managed_symbols"] == []
    assert [row["action"] for row in state()["changes"]] == ["removed", "added"]
    with transaction(temp_db) as db:
        assert not strategy_selection._same_session(db, {"id": runs[0]}, "NVDA")
    scores["NVDA"] = 5
    scan(35)
    scan(40)
    assert state()["managed_symbols"] == []
    with transaction(temp_db) as db:
        assert [row[0] for row in db.execute("SELECT ticker FROM run_symbols WHERE run=? ORDER BY rowid", (runs[0],))] == [
            "SPY", "MSFT",
        ]


def test_concurrent_publication_and_opt_out_are_fenced(temp_db, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from backend import paper_automation, scanner_membership

    now = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)
    run = paper_automation.start_automation(temp_db, paper_automation.AutomationStart(
        symbol="SPY", scanner=True,
    ))["run"]["id"]
    scanner_membership.update(temp_db, DEFAULT_PROFILE_ID, "live", run, True)
    with transaction(temp_db) as db:
        db.execute("UPDATE scanner_membership SET enabled_since=? WHERE run=?", ((now-timedelta(minutes=1)).isoformat(), run))
    earlier = quick_scanner._claim(temp_db, DEFAULT_PROFILE_ID, now, 60)
    current = quick_scanner._claim(temp_db, DEFAULT_PROFILE_ID, now + timedelta(minutes=5), 60)
    barrier = Barrier(2)

    def publish(scan_id, minute, score):
        at = now + timedelta(minutes=minute)
        rows = [dict(symbol="NVDA", score=score, label=None, bar_time=(at-timedelta(minutes=5)).isoformat())]
        barrier.wait(timeout=5)
        quick_scanner._save(temp_db, DEFAULT_PROFILE_ID, scan_id, rows, "complete", at, at, True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(publish, earlier, 0, 1)
        second = pool.submit(publish, current, 5, 6)
        first.result(timeout=10)
        second.result(timeout=10)
    assert quick_scanner.latest_scan("NVDA", db=temp_db, profile=DEFAULT_PROFILE_ID)["score"] == 6

    pending = quick_scanner._claim(temp_db, DEFAULT_PROFILE_ID, now + timedelta(minutes=10), 60)
    scanner_membership.update(temp_db, DEFAULT_PROFILE_ID, "live", run, False)
    scanner_membership.update(temp_db, DEFAULT_PROFILE_ID, "live", run, True)
    with transaction(temp_db) as db:
        db.execute("UPDATE scanner_membership SET enabled_since=? WHERE run=?", ((now+timedelta(minutes=11)).isoformat(), run))
        db.execute("UPDATE scanner_membership SET streaks_json=? WHERE run=?",
                   (json.dumps({"NVDA": [-1, now.isoformat()]}), run))
    at = now + timedelta(minutes=10)
    quick_scanner._save(temp_db, DEFAULT_PROFILE_ID, pending, [
        dict(symbol="NVDA", score=5, label=dict(attention=0.9, catalyst=False, regime="trend"),
             bar_time=(at-timedelta(minutes=5)).isoformat()),
    ], "complete", at, at, True)
    with transaction(temp_db) as db:
        assert scanner_membership.portfolio_state(db, DEFAULT_PROFILE_ID, "live")["managed_symbols"] == []
