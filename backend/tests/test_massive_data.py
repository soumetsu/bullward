"""Massive aggregates client: normalization, pagination, 429 backoff, plan limits. No network (MockTransport)."""
import asyncio
import os
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

from backend import massive_data
from backend.massive_data import MassiveClient, MassiveError, httpx

KEY = "MASSIVE-test-key-0123456789abcdef"


def row(t, o=100.0, h=101.0, l=99.0, c=100.5, v=1000, vw=100.2, n=12):
    return {"t": t, "o": o, "h": h, "l": l, "c": c, "v": v, "vw": vw, "n": n}


class FakeSleep:
    def __init__(self):
        self.calls = []

    async def __call__(self, seconds):
        self.calls.append(seconds)


class Recorder:
    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        reply = self.replies.pop(0)
        return reply(request) if callable(reply) else reply


def run(coro):
    return asyncio.run(coro)


class MassiveCase(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"MASSIVE_API_KEY": KEY})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        massive_data.set_client(None)

    def call(self, replies, coro_factory, **kwargs):
        recorder = Recorder(replies)
        sleep = FakeSleep()
        client = MassiveClient(transport=httpx.MockTransport(recorder), sleep=sleep, **kwargs)

        async def go():
            try:
                return await coro_factory(client)
            finally:
                await client.aclose()

        return run(go()), recorder, sleep


class NormalizeTests(unittest.TestCase):
    def test_filters_bad_rows_sorts_and_dedupes(self):
        rows = [row(3000), row(1000), row(2000, o=0), row(1000, c=100.9), {"t": True, "o": 1, "h": 1, "l": 1, "c": 1},
                "junk", row(4000, v=-5, vw=None, n=None), {"t": 5000, "o": "x", "h": 1, "l": 1, "c": 1}]
        out = massive_data.normalize_results(rows)
        self.assertEqual([r["t"] for r in out], [1000, 3000, 4000])
        self.assertEqual(out[0]["c"], 100.9)  # last duplicate wins
        self.assertEqual(out[2]["v"], 0.0)
        self.assertIsNone(out[2]["vw"])

    def test_safe_next_strips_key_and_refuses_other_hosts(self):
        url = massive_data._safe_next("https://api.massive.com/v2/aggs/ticker/AAPL/range/1/minute/1/2?cursor=abc&apiKey=SECRET")
        self.assertNotIn("SECRET", url)
        self.assertIn("cursor=abc", url)
        self.assertIsNone(massive_data._safe_next("https://evil.example.com/v2/aggs?cursor=1"))
        self.assertIsNone(massive_data._safe_next("http://api.massive.com/v2/aggs?cursor=1"))


class AggregateTests(MassiveCase):
    def test_pagination_follows_next_url_with_header_auth(self):
        page1 = httpx.Response(200, json={"status": "OK", "results": [row(1000), row(2000)],
                                          "next_url": "https://api.massive.com/v2/aggs/ticker/AAPL/range/1/minute/1000/9000?cursor=P2"})
        page2 = httpx.Response(200, json={"status": "DELAYED", "results": [row(3000)]})
        body, rec, _ = self.call([page1, page2], lambda c: c.aggregates("aapl", 1, "minute", 1000, 9000))
        self.assertEqual([r["t"] for r in body["results"]], [1000, 2000, 3000])
        self.assertEqual(body["pages"], 2)
        self.assertTrue(body["delayed"])
        self.assertFalse(body["truncated"])
        first, second = rec.requests
        self.assertEqual(first.url.path, "/v2/aggs/ticker/AAPL/range/1/minute/1000/9000")
        self.assertEqual(parse_qs(first.url.query.decode())["adjusted"], ["true"])
        self.assertEqual(parse_qs(second.url.query.decode()), {"cursor": ["P2"]})
        for request in rec.requests:
            self.assertEqual(request.headers["Authorization"], f"Bearer {KEY}")
            self.assertNotIn(KEY, str(request.url))

    def test_page_cap_truncates(self):
        nxt = "https://api.massive.com/v2/aggs/ticker/AAPL/range/1/minute/1/2?cursor=again"
        pages = [httpx.Response(200, json={"status": "OK", "results": [row(1000 * i)], "next_url": nxt})
                 for i in range(1, 4)]
        body, rec, _ = self.call(pages, lambda c: c.aggregates("AAPL", 1, "minute", 1, 2), max_pages=3)
        self.assertTrue(body["truncated"])
        self.assertEqual(len(rec.requests), 3)

    def test_429_backs_off_with_fake_sleep_then_succeeds(self):
        replies = [httpx.Response(429, json={"status": "ERROR"}),
                   httpx.Response(429, headers={"Retry-After": "7"}, json={}),
                   httpx.Response(200, json={"status": "OK", "results": [row(1000)]})]
        body, rec, sleep = self.call(replies, lambda c: c.aggregates("AAPL", 1, "day", 1, 2))
        self.assertEqual(len(body["results"]), 1)
        self.assertEqual(sleep.calls, [2.0, 7.0])
        self.assertEqual(len(rec.requests), 3)

    def test_429_exhausted_is_rate_limited(self):
        replies = [httpx.Response(429, json={})] * 4
        with self.assertRaises(MassiveError) as caught:
            self.call(replies, lambda c: c.aggregates("AAPL", 1, "day", 1, 2), max_retries=3)
        self.assertEqual(caught.exception.status, "rate_limited")

    def test_backoff_is_capped(self):
        replies = [httpx.Response(429, json={})] * 3 + [httpx.Response(200, json={"status": "OK", "results": []})]
        _, _, sleep = self.call(replies, lambda c: c.aggregates("AAPL", 1, "day", 1, 2), base_backoff=10, max_backoff=15)
        self.assertEqual(sleep.calls, [10, 15, 15])

    def test_plan_limit_is_not_entitled_without_links_or_key(self):
        reply = httpx.Response(403, json={"status": "NOT_AUTHORIZED", "message":
                                          f"Your plan doesn't include this data timeframe. Please upgrade your plan at https://polygon.io/pricing {KEY}"})
        with self.assertRaises(MassiveError) as caught:
            self.call([reply], lambda c: c.aggregates("AAPL", 1, "minute", 1, 2))
        self.assertEqual(caught.exception.status, "not_entitled")
        self.assertIn("plan", str(caught.exception))
        self.assertNotIn("https://", str(caught.exception))
        self.assertNotIn(KEY, str(caught.exception))

    def test_unauthorized_and_server_errors(self):
        with self.assertRaises(MassiveError) as caught:
            self.call([httpx.Response(401, json={"status": "ERROR"})], lambda c: c.aggregates("AAPL", 1, "day", 1, 2))
        self.assertEqual(caught.exception.status, "unauthorized")
        with self.assertRaises(MassiveError) as caught:
            self.call([httpx.Response(500, text="oops")], lambda c: c.aggregates("AAPL", 1, "day", 1, 2))
        self.assertEqual(caught.exception.status, "error")

    def test_unconfigured_makes_no_request(self):
        with patch.dict(os.environ, {"MASSIVE_API_KEY": ""}):
            with self.assertRaises(MassiveError) as caught:
                self.call([], lambda c: c.aggregates("AAPL", 1, "day", 1, 2))
        self.assertEqual(caught.exception.status, "unconfigured")

    def test_input_validation(self):
        for args in (("BAD TICKER", 1, "day", 1, 2), ("AAPL", 1, "fortnight", 1, 2), ("AAPL", 1, "day", 5, 2)):
            with self.assertRaises(MassiveError):
                self.call([], lambda c, a=args: c.aggregates(*a))

    def test_interval_mapping_and_repr_hides_key(self):
        reply = httpx.Response(200, json={"status": "OK", "results": []})
        _, rec, _ = self.call([reply], lambda c: c.interval_aggregates("SPY", "1h", 10, 20))
        self.assertEqual(rec.requests[0].url.path, "/v2/aggs/ticker/SPY/range/1/hour/10/20")
        self.assertNotIn(KEY, repr(MassiveClient()))


if __name__ == "__main__":
    unittest.main()
