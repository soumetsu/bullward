"""Massive news client: shape, cache, de-duplication, degradation and key secrecy. No network."""
import asyncio
import io
import logging
import os
import threading
import time
import unittest
from unittest.mock import patch

from backend import news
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


if __name__ == "__main__":
    unittest.main()
