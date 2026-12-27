"""Massive news client: shape, cache, de-duplication, degradation and key secrecy. No network."""
import asyncio
import io
import logging
import os
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from backend import news, news_store
from backend.database import migrate_database
from backend.news import httpx

try:
    import pytest
except ImportError:  # pragma: no cover - unittest-only environments
    pytest = None


def _mark(name):
    return getattr(pytest.mark, name) if pytest is not None else (lambda obj: obj)

SECRET = "sk-test-SECRET-massive-0123456789"


def article(index, ticker="AAPL", **extra):
    return {
        "id": f"id-{index}", "title": f"Headline {index}\x00 with\n control", "author": "A",
        "description": "D" * 400, "published_utc": f"2026-12-15T1{index % 10}:00:00Z",
        "article_url": f"https://example.com/{index}", "tickers": [ticker], "keywords": ["markets"],
        "publisher": {"name": "Wire", "homepage_url": "https://example.com"},
        "insights": [{"ticker": ticker, "sentiment": "negative", "sentiment_reasoning": "Because."}], **extra,
    }


class Recorder:
    def __init__(self, status=200, body=None, delay=0.0, error=None):
        self.status, self.body, self.delay, self.error = status, body, delay, error
        self.requests = []
        self.lock = threading.Lock()

    def __call__(self, request):
        with self.lock:
            self.requests.append(request)
        if self.delay:
            time.sleep(self.delay)
        if self.error:
            raise self.error
        body = self.body if self.body is not None else {"status": "OK", "results": [article(1), article(2)]}
        return httpx.Response(self.status, json=body)


class AsyncRecorder(Recorder):
    async def handle(self, request):
        self.requests.append(request)
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return httpx.Response(self.status, json=self.body or {"status": "OK", "results": [article(3)]})


class NewsTestCase(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {news.KEY_NAME: SECRET, news.ENABLE_NAME: ""})
        self.env.start()
        news.clear_cache()

    def tearDown(self):
        news.close()
        news._transport_override[0] = None
        news.clear_cache()
        self.env.stop()

    def use(self, handler):
        news.install_transport(httpx.MockTransport(handler))
        return handler


class FetchTests(NewsTestCase):
    def test_request_shape_and_normalized_items(self):
        handler = self.use(Recorder())
        result = news.fetch_news_sync("aapl", limit=5)
        self.assertEqual(result["status"], "ok")
        request, = handler.requests
        self.assertEqual(request.url.path, "/v2/reference/news")
        self.assertEqual(request.url.host, "api.massive.com")
        params = dict(request.url.params)
        self.assertEqual(params["ticker"], "AAPL")
        self.assertEqual(params["limit"], "5")
        self.assertEqual((params["order"], params["sort"]), ("desc", "published_utc"))
        self.assertIn("published_utc.gte", params)
        self.assertEqual(request.headers["authorization"], f"Bearer {SECRET}")
        self.assertNotIn(SECRET, str(request.url))
        item = result["items"][0]
        self.assertEqual(set(item), {"id", "title", "publisher", "published_utc", "tickers", "url", "description",
                                     "keywords", "insights", "macro"})
        self.assertNotIn("\x00", item["title"])
        self.assertNotIn("\n", item["title"])
        self.assertLessEqual(len(item["description"]), 280)
        self.assertEqual(item["insights"][0]["sentiment"], "negative")
        self.assertEqual(item["publisher"], "Wire")

    def test_market_scope_has_no_ticker_and_flags_macro(self):
        handler = self.use(Recorder(body={"results": [article(1, title="Fed holds rates; CPI ahead")]}))
        result = news.fetch_news_sync(None)
        self.assertEqual(result["scope"], "market")
        self.assertNotIn("ticker", dict(handler.requests[0].url.params))
        self.assertTrue(result["items"][0]["macro"])

    def test_ttl_cache_hits_and_expires(self):
        handler = self.use(Recorder())
        news.fetch_news_sync("AAPL")
        news.fetch_news_sync("AAPL")
        self.assertEqual(len(handler.requests), 1)
        news.fetch_news_sync("AAPL", ttl=0)  # still cached from first store
        self.assertEqual(len(handler.requests), 1)
        news.clear_cache()
        news.fetch_news_sync("AAPL", ttl=0)
        news.fetch_news_sync("AAPL", ttl=0)
        self.assertEqual(len(handler.requests), 3)

    @_mark("thread")
    def test_sync_in_flight_dedupe(self):
        handler = self.use(Recorder(delay=0.2))
        results = []
        threads = [threading.Thread(target=lambda: results.append(news.fetch_news_sync("MSFT"))) for _ in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(len(handler.requests), 1)
        self.assertEqual({r["status"] for r in results}, {"ok"})

    def test_async_in_flight_dedupe_and_close(self):
        handler = AsyncRecorder(delay=0.05)
        news._transport_override[0] = httpx.MockTransport(handler.handle)

        async def run():
            results = await asyncio.gather(*[news.fetch_news("NVDA") for _ in range(4)])
            await news.aclose()
            return results
        results = asyncio.run(run())
        self.assertEqual(len(handler.requests), 1)
        self.assertTrue(all(r["status"] == "ok" for r in results))
        self.assertIsNone(news._async_client)

    def test_failures_degrade_without_raising(self):
        for recorder, error in ((Recorder(status=401), "unauthorized"), (Recorder(status=429), "rate_limited"),
                                (Recorder(status=500), "http_500"), (Recorder(body={"nope": 1}), "malformed"),
                                (Recorder(error=httpx.ReadTimeout("slow")), "timeout"),
                                (Recorder(error=httpx.ConnectError("down")), "network")):
            news.clear_cache()
            self.use(recorder)
            result = news.fetch_news_sync("AAPL")
            self.assertEqual((result["status"], result["error"], result["items"]), ("error", error, []))

    def test_stale_result_served_after_failure(self):
        self.use(Recorder())
        fresh = news.fetch_news_sync("AAPL", ttl=0.01)
        time.sleep(0.03)
        self.use(Recorder(error=httpx.ReadTimeout("slow")))
        stale = news.fetch_news_sync("AAPL", ttl=0.01)
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["items"], fresh["items"])
        self.assertIn("stale", news.summarize_for_prompt(stale))

    def test_unconfigured_makes_no_request(self):
        handler = self.use(Recorder())
        with patch.dict(os.environ, {news.KEY_NAME: ""}):
            result = news.fetch_news_sync("AAPL")
        self.assertEqual(result["status"], "unconfigured")
        self.assertFalse(handler.requests)


class SecrecyTests(NewsTestCase):
    def test_key_never_in_results_errors_or_logs(self):
        stream = io.StringIO()
        handler_log = logging.StreamHandler(stream)
        root = logging.getLogger()
        root.addHandler(handler_log)
        old_level = root.level
        root.setLevel(logging.DEBUG)
        try:
            outputs = []
            for recorder in (Recorder(), Recorder(status=403), Recorder(error=httpx.ConnectError(f"boom {SECRET}"))):
                news.clear_cache()
                self.use(recorder)
                result = news.fetch_news_sync("AAPL")
                outputs.append(repr(result))
                outputs.append(news.summarize_for_prompt(result))
                outputs.append(repr(news.news_context("AAPL", ignore_news=False)))
        finally:
            root.removeHandler(handler_log)
            root.setLevel(old_level)
        self.assertNotIn(SECRET, "".join(outputs))
        self.assertNotIn(SECRET, stream.getvalue())
        self.assertNotIn(SECRET, repr(vars(news)))


class PromptTests(NewsTestCase):
    def test_summary_caps_dedupes_and_prefers_focus(self):
        items = [article(i, ticker="AAPL" if i % 2 else "SPY") for i in range(20)]
        result = {"status": "ok", "scope": "ticker", "items": [news.normalize_item(x) for x in items]}
        text = news.summarize_for_prompt([result, result], max_items=4, max_chars=400, focus="AAPL")
        lines = text.splitlines()
        self.assertLessEqual(len(lines), 4)
        self.assertLessEqual(len(text), 400)
        self.assertEqual(len(set(lines)), len(lines))
        self.assertIn("[AAPL:-]", lines[0])
        self.assertEqual(news.summarize_for_prompt({"status": "empty", "items": []}), "")

    def test_ignore_flag_skips_fetch_entirely(self):
        handler = self.use(Recorder())
        calls = []
        self.assertIsNone(news.news_context("AAPL", ignore_news=True, fetch=lambda *a, **k: calls.append(a)))
        self.assertIsNone(news.news_context("AAPL"))  # default off without BULLWARD_AI_NEWS
        self.assertFalse(calls)
        self.assertFalse(handler.requests)

    def test_default_is_configurable(self):
        with patch.dict(os.environ, {news.ENABLE_NAME: "1"}):
            self.assertFalse(news.resolve_ignore_news(None))
            self.assertTrue(news.resolve_ignore_news(True))
        self.assertTrue(news.resolve_ignore_news(None))

    def test_context_combines_ticker_and_market(self):
        handler = self.use(Recorder())
        context = news.news_context("AAPL", ignore_news=False)
        self.assertEqual(context["status"], "ok")
        self.assertGreater(context["count"], 0)
        self.assertEqual(len(handler.requests), 2)
        self.assertEqual(sorted("ticker" in dict(r.url.params) for r in handler.requests), [False, True])


class StorageTests(NewsTestCase):
    """Every request made with a database leaves its articles and what it covered there."""

    def setUp(self):
        super().setUp()
        self.directory = TemporaryDirectory(dir=Path.cwd())
        self.db = Path(self.directory.name) / "news.sqlite3"
        migrate_database(self.db)

    def tearDown(self):
        news.configure(None)
        self.directory.cleanup()
        super().tearDown()

    def rows(self, sql):
        with closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute(sql)]

    def test_sync_and_async_requests_store_articles_insights_and_coverage(self):
        self.use(Recorder())
        result = news.fetch_news_sync("AAPL", limit=5, db_path=self.db)
        handler = AsyncRecorder()
        news._transport_override[0] = httpx.MockTransport(handler.handle)

        async def run():
            await news.fetch_news(None, limit=5, db_path=self.db)
            await news.aclose()
        asyncio.run(run())
        self.assertEqual([row["article_uid"] for row in self.rows("SELECT * FROM news_articles ORDER BY article_uid")],
                         ["id-1", "id-2", "id-3"])
        # The archive keeps the provider's full text; the prompt item stays short.
        self.assertEqual({len(row["summary"]) for row in self.rows("SELECT summary FROM news_articles")}, {400})
        self.assertLessEqual(len(result["items"][0]["description"]), 280)
        self.assertEqual({(row["symbol"], row["sentiment"]) for row in self.rows("SELECT * FROM news_article_tickers")},
                         {("AAPL", "negative")})
        self.assertEqual([(row["symbol"], row["status"], row["article_count"])
                          for row in self.rows("SELECT * FROM news_coverage ORDER BY symbol")],
                         [("*", "ok", 1), ("AAPL", "ok", 2)])

    def test_configured_database_is_used_without_a_db_path_and_a_cache_hit_adds_no_coverage(self):
        self.use(Recorder())
        news.configure(self.db)
        news.fetch_news_sync("AAPL")
        news.fetch_news_sync("AAPL")
        self.assertEqual(len(self.rows("SELECT * FROM news_coverage")), 1)
        news.configure(None)
        news.clear_cache()
        news.fetch_news_sync("AAPL")
        self.assertEqual(len(self.rows("SELECT * FROM news_coverage")), 1)

    def test_an_empty_answer_and_each_kind_of_failure_are_stored_apart(self):
        found = []
        for recorder in (Recorder(body={"results": []}), Recorder(status=500), Recorder(body={"nope": 1}),
                         Recorder(error=httpx.ReadTimeout("slow")), Recorder(error=httpx.ConnectError("down"))):
            news.clear_cache()
            self.use(recorder)
            with closing(sqlite3.connect(self.db)) as connection, connection:
                connection.execute("DELETE FROM news_coverage")
            news.fetch_news_sync("AAPL", db_path=self.db)
            [row] = self.rows("SELECT * FROM news_coverage")
            found.append((row["status"], row["article_count"], row["note"]))
        self.assertEqual(found, [("ok", 0, None), ("error", 0, "http_500"), ("error", 0, "malformed"),
                                 ("unavailable", 0, "timeout"), ("unavailable", 0, "network")])

    def test_a_full_page_claims_only_the_part_of_the_window_it_returned(self):
        newest = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
        oldest = newest - timedelta(hours=3)
        self.use(Recorder(body={"results": [
            article(1, published_utc=newest.isoformat()), article(2, published_utc=oldest.isoformat())]}))
        news.fetch_news_sync("AAPL", limit=2, db_path=self.db)
        news.clear_cache()
        news.fetch_news_sync("AAPL", limit=3, db_path=self.db)
        full, whole = self.rows("SELECT * FROM news_coverage ORDER BY rowid")
        self.assertEqual(full["window_start_utc"], news_store.stamp(oldest))
        self.assertIn("Full page", full["note"])
        self.assertLess(whole["window_start_utc"], full["window_start_utc"])
        self.assertIsNone(whole["note"])

    def test_a_storage_problem_never_changes_the_result(self):
        self.use(Recorder())
        with self.assertLogs("backend.news", "WARNING") as logs:
            result = news.fetch_news_sync("AAPL", db_path=self.db.with_name("absent.sqlite3"))
        self.assertEqual((result["status"], len(result["items"])), ("ok", 2))
        self.assertIn("could not be stored", logs.output[0])
        self.assertFalse(self.db.with_name("absent.sqlite3").exists())

    def test_the_key_is_not_stored(self):
        self.use(Recorder())
        news.fetch_news_sync("AAPL", db_path=self.db)
        self.assertNotIn(SECRET, repr(self.rows("SELECT * FROM news_articles") + self.rows("SELECT * FROM news_coverage")))


class FreshnessTests(NewsTestCase):
    """A stale or partial search never looks like a fresh one."""

    NOW = datetime(2026, 12, 15, 16, 0, tzinfo=UTC)

    def item(self, uid="n1", **extra):
        return news.normalize_item({**article(1, **extra), "id": uid, "published_utc": "2026-12-15T15:00:00Z"})

    def decide(self, ticker, market, judge=None):
        """decision_news and its async counterpart for the same two (status, items) answers."""
        answers = {"AAPL": ticker, None: market}

        def fetch(symbol, *, limit):
            status, items = answers[symbol]
            return {"status": status, "scope": "ticker" if symbol else "market", "items": items, "error": None}
        states = []
        for call in (lambda: news.decision_news("AAPL", judge=judge, fetch=fetch, now=self.NOW),
                     lambda: asyncio.run(news.decision_news_async("AAPL", judge=judge, fetch=fetch, now=self.NOW))):
            news.clear_relevance_cache()
            states.append(call())
        news.clear_relevance_cache()
        self.assertEqual(states[0], states[1])
        return states[0]

    def test_only_a_complete_fresh_search_can_say_no_news(self):
        for ticker, market, status, covered in (
                ("empty", "empty", "no_news", "fresh"), ("ok", "empty", "no_news", "fresh"),
                ("stale", "ok", "unavailable", "stale"), ("empty", "stale", "unavailable", "stale"),
                ("error", "empty", "unavailable", "partial"), ("error", "error", "unavailable", "unavailable")):
            state = self.decide((ticker, []), (market, []))
            self.assertEqual((state["status"], state["coverage"], state["used"]), (status, covered, False))
        self.assertIn("stale", self.decide(("stale", []), ("ok", []))["reason"])

    def test_stale_headlines_are_labelled_for_the_judge_and_the_prompt(self):
        payloads = []

        def judge(payload):
            payloads.append(payload)
            return {"material": True, "reason": "earnings", "horizon": "intraday"}

        stale = self.decide(("stale", [self.item()]), ("ok", []), judge)
        self.assertEqual((stale["status"], stale["coverage"]), ("judged", "stale"))
        self.assertTrue(all("(stale feed)" in text for text in (stale["summary"], payloads[0]["headlines"])))
        fresh = self.decide(("ok", [self.item()]), ("ok", []), judge)
        self.assertEqual(fresh["coverage"], "fresh")
        self.assertNotIn("stale", fresh["summary"])

    def test_a_fresh_copy_of_a_headline_replaces_the_stale_one(self):
        item = self.item()
        results = [{"status": "stale", "items": [item, self.item("n2")]}, {"status": "ok", "items": [item]}]
        picked = {i["id"]: i.get("stale", False) for i in news.prefilter("AAPL", results, now=self.NOW)}
        self.assertEqual(picked, {"n1": False, "n2": True})
        self.assertNotIn("stale", item)                                      # the cached item is not changed


if __name__ == "__main__":
    unittest.main()
