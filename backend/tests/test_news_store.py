"""The SQLite news archive (schema v19): idempotent articles, coverage, causal reads and restart-safe verdicts."""
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
import sqlite3

import pytest

from backend import news_store
from backend.database import migrate_database

NOW = datetime(2026, 12, 15, 16, 0, tzinfo=UTC)


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "news.sqlite3"
    migrate_database(path)
    return path


def raw(uid="a1", *, at=NOW - timedelta(hours=1), title="Apple cuts its outlook", tickers=("AAPL", "MSFT"), **extra):
    published = at if isinstance(at, str) else at.isoformat().replace("+00:00", "Z")
    return {"id": uid, "title": title, "description": "Weaker demand in China.", "published_utc": published,
            "article_url": "https://example.com/a", "tickers": list(tickers), "publisher": {"name": "Wire"},
            "insights": [{"ticker": "AAPL", "sentiment": "negative", "sentiment_reasoning": "Lower guidance."}], **extra}


def rows(db, sql, *values):
    with closing(sqlite3.connect(db)) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute(sql, values)]


def found(db, words):
    return [row["rowid"] for row in rows(db, "SELECT rowid FROM news_fts WHERE news_fts MATCH ?", words)]


def test_articles_persist_with_sentiment_raw_payload_and_search_index(db):
    [key] = news_store.upsert_articles(db, [raw()], fetched_at=NOW)
    [stored] = rows(db, "SELECT * FROM news_articles")
    assert (stored["id"], stored["provider"], stored["article_uid"]) == (key, "massive", "a1")
    assert (stored["published_utc"], stored["fetched_at"]) == ("2026-12-15T15:00:00Z", "2026-12-15T16:00:00Z")
    assert (stored["publisher"], stored["url"]) == ("Wire", "https://example.com/a")
    assert json.loads(stored["raw_json"]) == raw()
    assert json.loads(stored["insights_json"]) == [
        {"ticker": "AAPL", "sentiment": "negative", "sentiment_reasoning": "Lower guidance."}]
    assert rows(db, "SELECT symbol, sentiment, sentiment_reasoning FROM news_article_tickers ORDER BY symbol") == [
        {"symbol": "AAPL", "sentiment": "negative", "sentiment_reasoning": "Lower guidance."},
        {"symbol": "MSFT", "sentiment": None, "sentiment_reasoning": None}]
    assert found(db, "outlook AND tickers:MSFT") == [key]


def test_the_same_article_again_changes_nothing(db):
    first = news_store.upsert_articles(db, [raw(), raw("a2")], fetched_at=NOW)
    before = rows(db, "SELECT * FROM news_articles"), rows(db, "SELECT * FROM news_article_tickers")
    assert news_store.upsert_articles(db, [raw(), raw("a2")], fetched_at=NOW + timedelta(hours=1)) == first
    assert (rows(db, "SELECT * FROM news_articles"), rows(db, "SELECT * FROM news_article_tickers")) == before


def test_a_correction_updates_text_tickers_and_index_but_never_becomes_older(db):
    [key] = news_store.upsert_articles(db, [raw()], fetched_at=NOW)
    fixed = raw(title="Apple raises its forecast", at=NOW - timedelta(hours=5), tickers=("AAPL",), insights=[
        {"ticker": "AAPL", "sentiment": "positive", "sentiment_reasoning": "Corrected."}])
    assert news_store.upsert_articles(db, [fixed], fetched_at=NOW + timedelta(hours=1)) == [key]
    [article] = news_store.query_articles(db, "AAPL", as_of_utc=NOW)
    assert (article["title"], article["sentiment"]) == ("Apple raises its forecast", "positive")
    assert (article["published_utc"], article["fetched_at"]) == ("2026-12-15T15:00:00Z", "2026-12-15T16:00:00Z")
    assert news_store.query_articles(db, "MSFT", as_of_utc=NOW) == []
    assert (found(db, "outlook"), found(db, "forecast"), found(db, "tickers:MSFT")) == ([], [key], [])


def test_unusable_articles_are_left_out_and_odd_fields_do_not_break_the_rest(db):
    bad = [None, raw(at="yesterday"), raw(at="2026-12-15T15:00:00"), raw(title="\x00 "), raw(uid=None)]
    odd = raw("odd", tickers=(), insights="none", publisher=None, article_url="javascript:alert(1)", description=7)
    odd["tickers"] = "AAPL"
    assert len(news_store.upsert_articles(db, [*bad, odd, raw("good")], fetched_at=NOW)) == 2
    [stored] = rows(db, "SELECT * FROM news_articles WHERE article_uid = 'odd'")
    assert (stored["url"], stored["publisher"], stored["summary"], stored["insights_json"]) == (None, None, None, "[]")
    assert news_store.upsert_articles(db, bad, fetched_at=NOW) == []


def test_reads_are_strictly_causal_to_the_fraction_of_a_second(db):
    news_store.upsert_articles(db, [
        raw("at", at=NOW), raw("after", at=NOW + timedelta(seconds=1)), raw("half", at=NOW + timedelta(milliseconds=500)),
        raw("other zone", at="2026-12-15T10:30:00-05:00"), raw("old", at=NOW - timedelta(hours=49))], fetched_at=NOW)

    def uids(as_of, **kwargs):
        return [a["article_uid"] for a in news_store.query_articles(db, "aapl", as_of_utc=as_of, **kwargs)]

    assert uids(NOW) == ["at", "other zone"]
    assert uids(NOW + timedelta(milliseconds=499)) == ["at", "other zone"]
    assert set(uids(NOW + timedelta(seconds=1))) == {"after", "half", "at", "other zone"}
    assert uids(NOW, lookback_hours=72) == ["at", "other zone", "old"]
    assert uids(NOW, limit=1) == ["at"]
    with pytest.raises(ValueError):
        uids(NOW.replace(tzinfo=None))
    with pytest.raises(ValueError):
        news_store.query_articles(db, "AAPL' OR 1=1 --", as_of_utc=NOW)


def test_reads_use_indexes(db, monkeypatch):
    seen, original = [], news_store.reader

    def traced(path):
        connection = original(path)
        connection.set_trace_callback(seen.append)
        return connection

    news_store.upsert_articles(db, [raw()], fetched_at=NOW)
    monkeypatch.setattr(news_store, "reader", traced)
    news_store.query_articles(db, "AAPL", as_of_utc=NOW)
    news_store.coverage(db, "AAPL", as_of_utc=NOW)
    news_store.latest_verdict(db, "AAPL", as_of_utc=NOW)
    news_store.active_tighten_verdict(db, "AAPL", now=NOW)
    selects = [sql for sql in seen if sql.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 5
    with closing(sqlite3.connect(db)) as connection:
        for sql in selects:
            plan = [row[3] for row in connection.execute("EXPLAIN QUERY PLAN " + sql)]
            assert all("USING" in step for step in plan if step.startswith(("SCAN", "SEARCH"))), (sql, plan)
            assert not any(step.startswith("SCAN") for step in plan), (sql, plan)


def record(db, minutes, status, count=0, symbol="AAPL", note=None):
    at = NOW + timedelta(minutes=minutes)
    news_store.record_coverage(db, symbol, fetched_at=at, window_start_utc=at - timedelta(hours=48), window_end_utc=at,
                               status=status, article_count=count, note=note)


def test_coverage_tells_an_empty_search_from_a_failed_or_missing_one(db):
    def status(minutes, symbol="AAPL"):
        return news_store.coverage(db, symbol, as_of_utc=NOW + timedelta(minutes=minutes))["status"]

    assert status(0) == "unknown"
    record(db, 0, "unavailable", note="timeout")
    assert (status(0), status(-1)) == ("unavailable", "unknown")
    record(db, 5, "ok")
    empty = news_store.coverage(db, "AAPL", as_of_utc=NOW + timedelta(minutes=5))
    assert (empty["status"], empty["article_count"], empty["note"]) == ("fresh", 0, None)
    assert (status(4), status(20), status(21)) == ("unavailable", "fresh", "stale")
    record(db, 30, "error", note="http_500")
    assert (status(30), status(30, None), status(30, "MSFT")) == ("stale", "unknown", "unknown")
    record(db, 31, "ok", 3, symbol=None)
    assert (status(31, None), status(31, "*")) == ("fresh", "fresh")
    with pytest.raises(ValueError):
        record(db, 40, "fine")


def test_one_fetch_is_stored_whole_or_not_at_all(db):
    given = dict(symbol="AAPL", fetched_at=NOW, window_start_utc=NOW - timedelta(hours=48), window_end_utc=NOW)
    assert len(news_store.record_fetch(db, [raw(), raw("a2")], status="ok", **given)) == 2
    assert rows(db, "SELECT symbol, status, article_count FROM news_coverage") == [
        {"symbol": "AAPL", "status": "ok", "article_count": 2}]
    given["window_start_utc"] = NOW + timedelta(hours=1)           # refused by the table: the window ends before it starts
    with pytest.raises(sqlite3.IntegrityError):
        news_store.record_fetch(db, [raw("a3")], status="ok", **given)
    assert len(rows(db, "SELECT 1 FROM news_articles")) == 2


def save(db, minutes=0, *, symbol="AAPL", side="long", action="tighten", lasts=30, acts_from=None, **changes):
    at = NOW + timedelta(minutes=minutes)
    return news_store.save_verdict(db, **{
        "symbol": symbol, "as_of_utc": at, "verdict": "adverse", "materiality": "material", "action": action,
        "tighten_until": at + timedelta(minutes=lasts) if action == "tighten" else None, "summary": "Guidance cut",
        "article_ids": ["a1", "a2"], "provider": "deepseek", "model": "m",
        "context": {"side": side, "acts_from": (acts_from or at).isoformat()}, **changes})


def test_verdicts_survive_and_are_read_causally(db):
    first, second = save(db), save(db, 60, action="none", verdict="favorable", context=None)
    latest = news_store.latest_verdict(db, "aapl", as_of_utc=NOW + timedelta(minutes=59))
    assert (latest["id"], latest["verdict"], latest["article_ids"]) == (first, "adverse", ["a1", "a2"])
    assert latest["context"]["side"] == "long" and "article_ids_json" not in latest
    plain = news_store.latest_verdict(db, "AAPL", as_of_utc=NOW + timedelta(minutes=60))
    assert (plain["id"], plain["article_ids"], plain["context"]) == (second, ["a1", "a2"], {})
    assert news_store.latest_verdict(db, "AAPL", as_of_utc=NOW - timedelta(seconds=1)) is None
    assert news_store.latest_verdict(db, "MSFT") is None


def test_active_tighten_verdict_follows_window_side_and_start(db):
    def active(minutes, **kwargs):
        verdict = news_store.active_tighten_verdict(db, "AAPL", now=NOW + timedelta(minutes=minutes), **kwargs)
        return verdict and verdict["id"]

    first = save(db)
    assert [active(m) for m in (-1, 0, 30, 31)] == [None, first, first, None]
    assert (active(1, side="long"), active(1, side="short")) == (first, None)
    before_open = save(db, 100, lasts=90, acts_from=NOW + timedelta(minutes=160))
    assert [active(m) for m in (101, 159, 160, 190, 191)] == [None, None, before_open, before_open, None]


@pytest.mark.parametrize("changes", [
    {"symbol": "no such"}, {"materiality": "maybe"}, {"action": "sell"}, {"action": "none", "tighten_until": NOW},
    {"tighten_until": None}])
def test_invalid_verdicts_are_refused(db, changes):
    with pytest.raises(ValueError):
        save(db, **changes)
    assert rows(db, "SELECT * FROM news_verdicts") == []


def test_a_missing_database_is_never_created(tmp_path):
    missing = tmp_path / "absent.sqlite3"
    for call in (lambda: news_store.upsert_articles(missing, [raw()]), lambda: save(missing),
                 lambda: news_store.query_articles(missing, "AAPL", as_of_utc=NOW)):
        with pytest.raises(sqlite3.OperationalError):
            call()
    assert not missing.exists()
