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
            legacy_mode=True,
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

    def generations():
        with transaction(temp_db) as db:
            return scanner_membership.admissions(db, runs[0])

    # Prompt 97: each admission gets a generation, kept apart from the capped change log and through an opt-out
    # and opt-in; owner confirmations are bound to it.
    first = generations()["NVDA"]
    assert first and first.startswith((now + timedelta(minutes=5)).isoformat()[:16]) and "|" in first
    scanner_membership.update(temp_db, DEFAULT_PROFILE_ID, "live", runs[0], False)
    scanner_membership.update(temp_db, DEFAULT_PROFILE_ID, "live", runs[0], True)
    with transaction(temp_db) as db:
        db.execute("UPDATE scanner_membership SET enabled_since=? WHERE run=?", (now.isoformat(), runs[0]))
    assert generations() == {"NVDA": first}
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
        streaks = json.loads(db.execute("SELECT streaks_json FROM scanner_membership WHERE run=?", (runs[0],)).fetchone()[0])
    assert generations() == {} and "NVDA" not in streaks.get("_admitted", {})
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
        legacy_mode=True,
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


def test_ranking_runs_outside_the_writer_lock(temp_db, monkeypatch):
    """Prompt 87 G16: another writer can commit while the scan ranks; the writer lock covers only the writes."""
    import sqlite3
    probes = []
    real_rank = quick_scanner.ticker_ranking.rank_instruments

    def rank(rows, **kwargs):
        writer = sqlite3.connect(temp_db, timeout=0.2)
        try:
            writer.execute("BEGIN IMMEDIATE")
            writer.rollback()
            probes.append("writer_ok")
        except sqlite3.OperationalError:
            probes.append("writer_blocked")
        finally:
            writer.close()
        return real_rank(rows, **kwargs)

    async def label(task, **args):
        return ai_router.AIResult(None, "none", None, False, "unconfigured", 0)

    monkeypatch.setattr(quick_scanner.ticker_ranking, "rank_instruments", rank)
    monkeypatch.setattr(ai_router, "ask_json", label)
    now = seeded_market(temp_db)
    run = asyncio.run(quick_scanner.scan(temp_db, DEFAULT_PROFILE_ID, now=now))
    assert run["rows"] and probes and set(probes) == {"writer_ok"}


def test_label_reuse_requires_every_model_input_unchanged(temp_db):
    """Prompt 87 G18: a changed quote input within the same bar invalidates the cached label."""
    prior = {"symbol": "NVDA", "bar_time": "t1", "score": 3, "breakout": True, "signals": {"rsi": "ok"},
             "last": 101.0, "spread_pct": 0.02, "label": {"attention": 0.7}, "_news_digest": "n1",
             "composite_score": 9.5}
    with transaction(temp_db) as connection:
        connection.execute("INSERT INTO quick_scan_runs(profile, started_at, finished_at, status, rows_json) "
                           "VALUES (?, 't', 't', 'complete', ?)", (DEFAULT_PROFILE_ID, json.dumps([prior])))
    fresh = {key: value for key, value in prior.items() if key not in ("label", "composite_score")}
    news_map = {"NVDA": "n1"}
    assert quick_scanner._cached_labels_if_unchanged(temp_db, DEFAULT_PROFILE_ID, [dict(fresh)], news_map) == {
        "NVDA": {"attention": 0.7}}
    moved = dict(fresh, last=101.4)
    assert quick_scanner._cached_labels_if_unchanged(temp_db, DEFAULT_PROFILE_ID, [moved], news_map) is None
    assert quick_scanner._cached_labels_if_unchanged(temp_db, DEFAULT_PROFILE_ID, [dict(fresh)], {"NVDA": "n2"}) is None


def test_claim_committed_before_a_cancel_is_closed(temp_db):
    """Prompt 87 G18: a running claim left by a cancelled scan is closed, so the next scan is not blocked."""
    now = datetime(2026, 12, 18, 16, 0, tzinfo=UTC)
    quick_scanner._claim(temp_db, DEFAULT_PROFILE_ID, now, 0)
    quick_scanner._close_claim(temp_db, DEFAULT_PROFILE_ID, now)
    with transaction(temp_db) as connection:
        assert connection.execute("SELECT status FROM quick_scan_runs WHERE profile=?",
                                  (DEFAULT_PROFILE_ID,)).fetchone()[0] == "error"
    quick_scanner._claim(temp_db, DEFAULT_PROFILE_ID, now + timedelta(seconds=1), 0)   # not blocked


def test_membership_ranking_for_opted_in_books_runs_outside_the_writer_lock(temp_db, monkeypatch):
    """AC-8: a complete regular-session scan with an opted-in book ranks its membership before the writer lock."""
    import sqlite3

    from backend import paper_automation, scanner_membership, ticker_ranking

    now = seeded_market(temp_db)
    run = paper_automation.start_automation(temp_db, paper_automation.AutomationStart(
        legacy_mode=True,
        book="live", symbol="SPY", symbols=["SPY", "MSFT"], scanner=True))["run"]["id"]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now - timedelta(seconds=1)

    monkeypatch.setattr(scanner_membership, "datetime", Clock)
    assert scanner_membership.update(temp_db, DEFAULT_PROFILE_ID, "live", run, True)["enabled"]

    def statistics(db, profile, time):
        return [dict(symbol=symbol, bar_time=(time - timedelta(minutes=5)).isoformat(), score=score, rsi=52,
                     label=None, signals={}) for symbol, score in {"NVDA": 5, "SPY": 0, "MSFT": 0}.items()]

    async def label(task, **args):
        output = quick_scanner.Labels(tickers=[quick_scanner.Label(
            symbol="NVDA", attention=0.9, regime="trend", catalyst=False, reason="Trend and volume align.",
            strategy="sma")])
        return ai_router.AIResult(output, "deepseek", "fixture", False, None, 0)

    probes, real_rank = [], ticker_ranking.rank_instruments

    def rank(rows, **kwargs):
        writer = sqlite3.connect(temp_db, timeout=0.2)
        try:
            writer.execute("BEGIN IMMEDIATE")
            writer.rollback()
            probes.append("writer_ok")
        except sqlite3.OperationalError:
            probes.append("writer_blocked")
        finally:
            writer.close()
        return real_rank(rows, **kwargs)

    monkeypatch.setattr(quick_scanner, "_statistics_for_profile", statistics)
    monkeypatch.setattr(ai_router, "ask_json", label)
    monkeypatch.setattr(ticker_ranking, "rank_instruments", rank)
    asyncio.run(quick_scanner.scan(temp_db, DEFAULT_PROFILE_ID, now=now))
    assert len(probes) >= 2 and set(probes) == {"writer_ok"}, probes   # profile ranking and membership ranking


def test_label_reuse_requires_the_same_batch(temp_db):
    """AC-9: a ticker leaving the batch changes what the model saw, so the remaining labels are not reused."""
    rows = [{"symbol": symbol, "bar_time": "t1", "score": 3, "label": {"attention": 0.7}, "_news_digest": "n"}
            for symbol in ("NVDA", "AMD")]
    with transaction(temp_db) as connection:
        connection.execute("INSERT INTO quick_scan_runs(profile, started_at, finished_at, status, rows_json) "
                           "VALUES (?, 't', 't', 'complete', ?)", (DEFAULT_PROFILE_ID, json.dumps(rows)))
    same = [{"symbol": row["symbol"], "bar_time": "t1", "score": 3} for row in rows]
    news_map = {"NVDA": "n", "AMD": "n"}
    assert quick_scanner._cached_labels_if_unchanged(temp_db, DEFAULT_PROFILE_ID, same, news_map) is not None
    assert quick_scanner._cached_labels_if_unchanged(temp_db, DEFAULT_PROFILE_ID, same[:1], news_map) is None


def test_label_reuse_counts_an_unlabelled_candidate_in_the_batch(temp_db):
    """AC2-6: the model saw NVDA and QQQ but labelled only NVDA; once QQQ leaves, NVDA's label is not reused."""
    rows = [{"symbol": "NVDA", "bar_time": "t1", "score": 3, "label": {"attention": 0.7}, "_news_digest": "n"},
            {"symbol": "QQQ", "bar_time": "t1", "score": 2, "label": None, "_news_digest": "n"},
            {"symbol": "SPY", "bar_time": "t1", "score": 0, "label": None}]          # unscored: never a candidate
    with transaction(temp_db) as connection:
        connection.execute("INSERT INTO quick_scan_runs(profile, started_at, finished_at, status, rows_json) "
                           "VALUES (?, 't', 't', 'complete', ?)", (DEFAULT_PROFILE_ID, json.dumps(rows)))
    nvda = [{"symbol": "NVDA", "bar_time": "t1", "score": 3}]
    assert quick_scanner._cached_labels_if_unchanged(temp_db, DEFAULT_PROFILE_ID, nvda, {"NVDA": "n"}) is None


def test_a_precompute_miss_defers_admission_instead_of_ranking_under_the_lock(temp_db, monkeypatch):
    """AC-8 follow-up: when a book's inputs moved after the precompute (a removal in this pass, a fill), the writer
    transaction must not rank again; admissions wait one scan and admission streaks carry over unchanged."""
    from backend import paper_automation, scanner_membership, ticker_ranking

    now = seeded_market(temp_db)
    run = paper_automation.start_automation(temp_db, paper_automation.AutomationStart(
        legacy_mode=True,
        book="live", symbol="SPY", symbols=["SPY", "MSFT"], scanner=True))["run"]["id"]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now - timedelta(seconds=1)

    monkeypatch.setattr(scanner_membership, "datetime", Clock)
    assert scanner_membership.update(temp_db, DEFAULT_PROFILE_ID, "live", run, True)["enabled"]
    bar = (now - timedelta(minutes=5)).isoformat()
    carried = {"NVDA": [-1, (now - timedelta(minutes=10)).isoformat()]}
    with transaction(temp_db) as connection:
        connection.execute("UPDATE scanner_membership SET streaks_json=? WHERE run=?", (json.dumps(carried), run))

    def never(*_args, **_kwargs):
        raise AssertionError("ranked inside the writer transaction")

    monkeypatch.setattr(ticker_ranking, "rank_instruments", never)
    rows = [dict(symbol="NVDA", bar_time=bar, score=5, rsi=52, signals={},
                 label={"attention": 0.9, "regime": "trend", "catalyst": False, "reason": "r", "strategy": "sma"})]
    with transaction(temp_db) as connection:
        scanner_membership.reconcile(connection, DEFAULT_PROFILE_ID, 1, rows, now - timedelta(minutes=1), now,
                                     {"NVDA", "SPY", "MSFT"}, precomputed={})
        members = {row[0] for row in connection.execute("SELECT ticker FROM run_symbols WHERE run=?", (run,))}
        streaks = json.loads(connection.execute("SELECT streaks_json FROM scanner_membership WHERE run=?",
                                                (run,)).fetchone()[0])
    assert "NVDA" not in members and streaks["NVDA"] == carried["NVDA"]


def test_a_holdings_change_reranks_outside_the_writer_lock(temp_db, monkeypatch):
    """AC3-2: holdings that move between the ranking and the write release the transaction and rank again on a
    reader; no ranking ever runs while the scan holds the writer lock."""
    import sqlite3

    from backend import ticker_ranking

    now = seeded_market(temp_db)

    def statistics(db, profile, time):
        return [dict(symbol=symbol, bar_time=(time - timedelta(minutes=5)).isoformat(), score=score, rsi=52,
                     label=None, signals={}) for symbol, score in {"NVDA": 5, "SPY": 0}.items()]

    async def label(task, **args):
        return ai_router.AIResult(quick_scanner.Labels(tickers=[]), "deepseek", "fixture", False, None, 0)

    calls = []
    real_held = quick_scanner._profile_held_symbols

    def held(connection, profile):
        calls.append(1)
        return set() if len(calls) == 1 else real_held(connection, profile) | {"NVDA"}   # a fill lands mid-scan

    probes, real_rank = [], ticker_ranking.rank_instruments

    def rank(rows, **kwargs):
        writer = sqlite3.connect(temp_db, timeout=0.2)
        try:
            writer.execute("BEGIN IMMEDIATE")
            writer.rollback()
            probes.append("writer_ok")
        except sqlite3.OperationalError:
            probes.append("writer_blocked")
        finally:
            writer.close()
        return real_rank(rows, **kwargs)

    monkeypatch.setattr(quick_scanner, "_statistics_for_profile", statistics)
    monkeypatch.setattr(quick_scanner, "_profile_held_symbols", held)
    monkeypatch.setattr(ai_router, "ask_json", label)
    monkeypatch.setattr(ticker_ranking, "rank_instruments", rank)
    result = asyncio.run(quick_scanner.scan(temp_db, DEFAULT_PROFILE_ID, now=now))
    assert len(calls) >= 4 and len(probes) >= 2 and set(probes) == {"writer_ok"}, (calls, probes)
    assert result["status"] in ("complete", "deterministic")
