"""Durable news archive over the schema v19 tables: articles, per-symbol sentiment, fetch coverage and news verdicts.

Tier 2 only. The tables, indexes and full-text triggers belong to backend/database.py; there is no DDL here, and a
missing or older database raises sqlite3.Error for the caller to handle.

Every stored time is ``YYYY-MM-DDTHH:MM:SSZ``, so text order is time order. An event with a fraction of a second is
stored one second later and an ``as_of`` is cut to its second. A read for ``as_of`` therefore never returns anything
published or decided after it. For the same reason a corrected article never moves to an earlier publication time. The
text itself is always the newest version the provider sent: v19 keeps one row per article, not its earlier wordings.
Reads go through the primary keys and the v19 indexes and are bounded.
"""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import re
import sqlite3

from .database import BUSY_TIMEOUT_MS

PROVIDER = "massive"
MARKET = "*"                      # the coverage symbol of a market-wide request
OK, ERROR, UNAVAILABLE = "ok", "error", "unavailable"
COVERAGE_STATUSES = (OK, ERROR, UNAVAILABLE)
MATERIAL, NOT_MATERIAL = "material", "not_material"
TIGHTEN, NO_ACTION = "tighten", "none"
FRESH_FOR = timedelta(minutes=15)  # a successful fetch older than this no longer proves that nothing new came out
MAX_ROWS = 500
RECENT_VERDICTS = 2000             # newest rows looked at when verdicts are restored after a restart
MAX_JSON = 20_000
_SECOND = timedelta(seconds=1)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
_SYMBOL = re.compile(r"[A-Z0-9.\-:]{1,16}")
_SENTIMENTS = ("positive", "neutral", "negative")


# --------------------------------------------------------------------------- times and text

def moment(value) -> datetime:
    """Aware UTC datetime. Raises ValueError for text that is not a time and for a time without a zone."""
    at = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    if at.tzinfo is None:
        raise ValueError("News times must include a timezone.")
    return at.astimezone(UTC)


def _text(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def cutoff(value) -> str:
    """Stored form of a read limit: cut to the second."""
    return _text(moment(value))


def stamp(value) -> str:
    """Stored form of an event: a started second counts as the next one."""
    at = moment(value)
    return _text(at.replace(microsecond=0) + _SECOND if at.microsecond else at)


def plain(value: str) -> str:
    """One line without control characters."""
    return " ".join(_CONTROL.sub(" ", value).split())


def _clean(value, limit: int) -> str | None:
    return (plain(value)[:limit] or None) if isinstance(value, str) else None


def _list(value) -> list:
    return value if isinstance(value, list) else []


def _symbol(value) -> str | None:
    text = str(value or "").strip().upper()
    return text if _SYMBOL.fullmatch(text) else None


def ticker(symbol) -> str:
    clean = _symbol(symbol)
    if clean is None:
        raise ValueError("Invalid ticker symbol.")
    return clean


def _coverage_symbol(symbol) -> str:
    return MARKET if symbol in (None, MARKET) else ticker(symbol)


# --------------------------------------------------------------------------- connections

def _writer(db_path, timeout_ms=BUSY_TIMEOUT_MS):
    """Read-write connection to an existing database. It never creates a file."""
    connection = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=rw", uri=True, timeout=timeout_ms / 1000,
                                 isolation_level=None)
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def reader(db_path):
    connection = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True,
                                 timeout=BUSY_TIMEOUT_MS / 1000)
    connection.row_factory = sqlite3.Row
    return connection


def _write(db_path, work, timeout_ms=BUSY_TIMEOUT_MS):
    """Run ``work(connection)`` in one short write transaction."""
    with closing(_writer(db_path, timeout_ms)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        try:
            result = work(connection)
            connection.execute("COMMIT")
            return result
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise


# --------------------------------------------------------------------------- articles

def _record(article, provider) -> dict | None:
    """One storable article from a raw Massive result or a normalized item (news.normalize_item), or None when it has
    no title, identity or readable publication time: without a time it could not be read causally."""
    if not isinstance(article, dict):
        return None
    title, uid = _clean(article.get("title"), 500), _clean(article.get("id"), 200)
    try:
        published = stamp(article.get("published_utc"))
    except ValueError:
        return None
    if not title or not uid:
        return None
    publisher = article.get("publisher")
    url = article.get("article_url") or article.get("url")
    insights, sentiments = [], {}
    for entry in _list(article.get("insights")):
        symbol = _symbol(entry.get("ticker")) if isinstance(entry, dict) else None
        if symbol is None:
            continue
        sentiment = entry.get("sentiment") if entry.get("sentiment") in _SENTIMENTS else None
        reasoning = _clean(entry.get("sentiment_reasoning") or entry.get("reasoning"), 1000)
        insights.append({"ticker": symbol, "sentiment": sentiment, "sentiment_reasoning": reasoning})
        sentiments.setdefault(symbol, (sentiment, reasoning))
    tickers = dict.fromkeys(filter(None, map(_symbol, _list(article.get("tickers")))))
    raw = json.dumps(article, ensure_ascii=False, sort_keys=True, default=str)
    return {
        "provider": provider, "uid": uid, "published": published, "title": title,
        "summary": _clean(article.get("description") or article.get("summary"), 4000),
        "publisher": _clean(publisher.get("name") if isinstance(publisher, dict) else publisher, 200),
        "url": _clean(url, 1000) if isinstance(url, str) and url.startswith(("https://", "http://")) else None,
        "insights": json.dumps(insights[:50], ensure_ascii=False),
        "raw": raw if len(raw) <= MAX_JSON else "{}",
        "symbols": {symbol: sentiments.get(symbol, (None, None)) for symbol in [*tickers, *sentiments][:50]},
    }


def _upsert(connection, record, fetched) -> int:
    connection.execute(
        """INSERT INTO news_articles (provider, article_uid, published_utc, fetched_at, title, summary, publisher, url,
                                      insights_json, raw_json)
           VALUES (:provider, :uid, :published, :fetched, :title, :summary, :publisher, :url, :insights, :raw)
           ON CONFLICT(provider, article_uid) DO UPDATE SET
               published_utc = max(published_utc, excluded.published_utc), title = excluded.title,
               summary = excluded.summary, publisher = excluded.publisher, url = excluded.url,
               insights_json = excluded.insights_json, raw_json = excluded.raw_json
           WHERE (title, summary, publisher, url, insights_json, raw_json) IS NOT
                 (excluded.title, excluded.summary, excluded.publisher, excluded.url, excluded.insights_json,
                  excluded.raw_json)""",
        {**{key: value for key, value in record.items() if key != "symbols"}, "fetched": fetched})
    article_id, = connection.execute("SELECT id FROM news_articles WHERE provider = ? AND article_uid = ?",
                                     (record["provider"], record["uid"])).fetchone()
    stored = {symbol: (sentiment, reasoning) for symbol, sentiment, reasoning in connection.execute(
        "SELECT symbol, sentiment, sentiment_reasoning FROM news_article_tickers WHERE article_id = ?", (article_id,))}
    for symbol in stored.keys() - record["symbols"].keys():
        connection.execute("DELETE FROM news_article_tickers WHERE article_id = ? AND symbol = ?", (article_id, symbol))
    for symbol, values in record["symbols"].items():
        if stored.get(symbol) != values:
            connection.execute(
                """INSERT INTO news_article_tickers (article_id, symbol, sentiment, sentiment_reasoning)
                   VALUES (?, ?, ?, ?) ON CONFLICT(article_id, symbol) DO UPDATE SET
                       sentiment = excluded.sentiment, sentiment_reasoning = excluded.sentiment_reasoning""",
                (article_id, symbol, *values))
    return article_id


def upsert_articles(db_path, articles, *, provider: str = PROVIDER, fetched_at=None) -> list[int]:
    """Store articles and return their row ids. The same articles again change nothing, a corrected one is updated in
    place, and ``fetched_at`` keeps the first time an article was seen. Unusable articles are left out."""
    records = [record for record in (_record(article, provider) for article in articles) if record]
    fetched = stamp(fetched_at or datetime.now(UTC))
    if not records:
        return []
    return _write(db_path, lambda connection: [_upsert(connection, record, fetched) for record in records])


# --------------------------------------------------------------------------- coverage

def _coverage_row(symbol, fetched_at, window_start_utc, window_end_utc, status, article_count, note):
    if status not in COVERAGE_STATUSES:
        raise ValueError(f"Coverage status must be one of {', '.join(COVERAGE_STATUSES)}.")
    return (_coverage_symbol(symbol), stamp(fetched_at), stamp(window_start_utc), cutoff(window_end_utc), status,
            int(article_count), _clean(note, 200))


def _insert_coverage(connection, row):
    connection.execute("INSERT OR REPLACE INTO news_coverage VALUES (?, ?, ?, ?, ?, ?, ?)", row)


def record_coverage(db_path, symbol, *, fetched_at, window_start_utc, window_end_utc, status, article_count,
                    note=None) -> None:
    """What one request proved. ``ok`` with no articles is a fresh search that found nothing; ``error`` and
    ``unavailable`` say nothing about the news. ``symbol`` None is a market-wide request."""
    row = _coverage_row(symbol, fetched_at, window_start_utc, window_end_utc, status, article_count, note)
    _write(db_path, lambda connection: _insert_coverage(connection, row))


def record_fetch(db_path, articles, *, symbol, fetched_at, window_start_utc, window_end_utc, status, note=None,
                 provider: str = PROVIDER, timeout_ms: int = BUSY_TIMEOUT_MS) -> list[int]:
    """The articles and the coverage of one request, stored together."""
    records = [record for record in (_record(article, provider) for article in articles) if record]
    row = _coverage_row(symbol, fetched_at, window_start_utc, window_end_utc, status, len(records), note)

    def work(connection):
        ids = [_upsert(connection, record, row[1]) for record in records]
        _insert_coverage(connection, row)
        return ids

    return _write(db_path, work, timeout_ms)


def coverage(db_path, symbol, *, as_of_utc) -> dict:
    """What was known at ``as_of_utc``: ``fresh`` (a request at most FRESH_FOR ago succeeded), ``stale`` (the newest
    success is older), ``unavailable`` (requests only failed) or ``unknown`` (nothing was requested)."""
    at = cutoff(as_of_utc)
    with closing(reader(db_path)) as connection:
        # The primary key (symbol, fetched_at, ...) serves both lookups in time order.
        newest, good = (connection.execute(
            f"""SELECT * FROM news_coverage WHERE symbol = ? AND fetched_at <= ? {extra}
                ORDER BY fetched_at DESC LIMIT 1""", (_coverage_symbol(symbol), at)).fetchone()
            for extra in ("", "AND status = 'ok'"))
    if newest is None:
        return {"status": "unknown", "fetched_at": None, "window_start_utc": None, "window_end_utc": None,
                "article_count": 0, "note": None}
    shown = good or newest
    status = "unavailable" if good is None else \
        "fresh" if moment(at) - moment(good["window_end_utc"]) <= FRESH_FOR else "stale"
    return {"status": status, **{key: shown[key] for key in ("fetched_at", "window_start_utc", "window_end_utc",
                                                             "article_count")}, "note": newest["note"]}


# --------------------------------------------------------------------------- reading articles

def article(row) -> dict:
    """The fields of a joined news_articles and news_article_tickers row, without the raw provider payload."""
    return {"id": row["id"], "article_uid": row["article_uid"], "provider": row["provider"], "symbol": row["symbol"],
            "published_utc": row["published_utc"], "fetched_at": row["fetched_at"], "title": row["title"],
            "summary": row["summary"], "publisher": row["publisher"], "url": row["url"], "sentiment": row["sentiment"],
            "sentiment_reasoning": row["sentiment_reasoning"], "insights": json.loads(row["insights_json"])}


ARTICLE_COLUMNS = ("a.id, a.article_uid, a.provider, a.published_utc, a.fetched_at, a.title, a.summary, a.publisher, "
                   "a.url, a.insights_json, t.symbol, t.sentiment, t.sentiment_reasoning")


def _limit(limit) -> int:
    return max(1, min(int(limit), MAX_ROWS))


def query_articles(db_path, symbol, *, as_of_utc, lookback_hours: float = 48, limit: int = 20) -> list[dict]:
    """The symbol's articles published in the ``lookback_hours`` up to and including ``as_of_utc``, newest first."""
    at = moment(as_of_utc)
    with closing(reader(db_path)) as connection:
        rows = connection.execute(
            # CROSS JOIN keeps the publication index outside: newest first inside the window, stopping at the limit.
            f"""SELECT {ARTICLE_COLUMNS} FROM news_articles a CROSS JOIN news_article_tickers t
                WHERE t.article_id = a.id AND t.symbol = ? AND a.published_utc >= ? AND a.published_utc <= ?
                ORDER BY a.published_utc DESC, a.id DESC LIMIT ?""",
            (ticker(symbol), cutoff(at - timedelta(hours=lookback_hours)), cutoff(at), _limit(limit))).fetchall()
    return [article(row) for row in rows]


# --------------------------------------------------------------------------- verdicts

def save_verdict(db_path, *, symbol, as_of_utc, verdict, materiality, action, summary, tighten_until=None,
                 article_ids=(), provider=None, model=None, created_at=None, context=None) -> int:
    """Store one Tier-2 news verdict and return its row id.

    ``context`` holds JSON facts that v19 has no column for (the position side a held-news verdict was judged for and
    its exact window). It is stored beside the article ids in ``article_ids_json``; the readers here split it again."""
    if materiality not in (MATERIAL, NOT_MATERIAL) or action not in (TIGHTEN, NO_ACTION):
        raise ValueError("Unknown verdict materiality or action.")
    if (action == TIGHTEN) != (tighten_until is not None):
        raise ValueError("A tighten verdict, and only that, needs tighten_until.")
    ids = [str(value) for value in article_ids]
    row = (ticker(symbol), stamp(as_of_utc), str(verdict), materiality, action,
           None if tighten_until is None else cutoff(tighten_until), _clean(summary, 500) or "",
           json.dumps({"article_ids": ids, "context": context} if context else ids), provider, model,
           stamp(created_at or datetime.now(UTC)))
    return _write(db_path, lambda connection: connection.execute(
        """INSERT INTO news_verdicts (symbol, as_of_utc, verdict, materiality, action, tighten_until, summary,
                                      article_ids_json, provider, model, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", row).lastrowid)


def verdict(row) -> dict:
    data, stored = dict(row), json.loads(row["article_ids_json"])
    del data["article_ids_json"]
    combined = isinstance(stored, dict)
    data["article_ids"] = list(stored.get("article_ids") or []) if combined else stored
    data["context"] = dict(stored.get("context") or {}) if combined else {}
    return data


def latest_verdict(db_path, symbol, *, as_of_utc=None) -> dict | None:
    """The newest verdict for the symbol at ``as_of_utc`` (default now)."""
    with closing(reader(db_path)) as connection:
        row = connection.execute(
            "SELECT * FROM news_verdicts WHERE symbol = ? AND as_of_utc <= ? ORDER BY as_of_utc DESC, id DESC LIMIT 1",
            (ticker(symbol), cutoff(as_of_utc or datetime.now(UTC)))).fetchone()
    return None if row is None else verdict(row)


def active_tighten_verdict(db_path, symbol, *, now, side: str | None = None) -> dict | None:
    """The tighten verdict that acts at ``now`` and lasts longest, or None. A verdict given before the open acts from
    the ``acts_from`` in its context. ``side`` keeps only verdicts judged for that position side."""
    at = moment(now)
    with closing(reader(db_path)) as connection:
        rows = connection.execute(
            """SELECT * FROM news_verdicts WHERE symbol = ? AND as_of_utc <= ? AND as_of_utc >= ? AND action = ?
                      AND tighten_until >= ? ORDER BY tighten_until DESC, id DESC""",
            (ticker(symbol), cutoff(at), cutoff(at - timedelta(days=10)), TIGHTEN, cutoff(at))).fetchall()
    for found in map(verdict, rows):
        context = found["context"]
        if side is not None and context.get("side") not in (None, side):
            continue
        if context.get("acts_from") is None or moment(context["acts_from"]) <= at:
            return found
    return None


def recent_verdicts(db_path, *, since, until) -> list[dict]:
    """Verdicts of every symbol between two times, oldest first, out of the newest RECENT_VERDICTS rows."""
    with closing(reader(db_path)) as connection:
        rows = connection.execute(
            """SELECT * FROM (SELECT * FROM news_verdicts ORDER BY id DESC LIMIT ?)
               WHERE as_of_utc >= ? AND as_of_utc <= ? ORDER BY id""",
            (RECENT_VERDICTS, cutoff(since), cutoff(until))).fetchall()
    return [verdict(row) for row in rows]
