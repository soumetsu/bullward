"""Regression tests for review findings on deep history and Massive pagination (worker fix-review-b).

Offline and deterministic: Schwab and Massive are served by httpx.MockTransport fakes from test_history, each
test uses a temporary SQLite database, and fixed clocks are passed explicitly.
"""
import asyncio
import unittest
from contextlib import suppress

from backend import history, massive_data
from backend.massive_data import httpx
from backend.tests.test_history import NOW, HistoryCase, MassiveFake, SchwabFake, ms


class DailyAlignmentTests(HistoryCase):
    """Finding 3b: Schwab stamps daily bars at midnight US/Central; split 1d gaps must not lose a day."""

    def test_align_1d_snaps_to_whole_eastern_days(self):
        self.assertEqual(history._align(ms("2026-12-14T05:30:00"), ms("2026-12-15T05:30:00"), "1d"),
                         (ms("2026-12-14T05:00:00"), ms("2026-12-16T05:00:00")))
        whole = (ms("2026-12-14T05:00:00"), ms("2026-12-15T05:00:00"))
        self.assertEqual(history._align(*whole, "1d"), whole)

    def test_unaligned_daily_window_then_whole_day_keeps_the_bar(self):
        fake = SchwabFake(daily_hour=6)  # 06:00Z = midnight US/Central in winter
        first = self.get("AAPL", "1d", "2026-12-14T05:30:00Z", "2026-12-15T05:30:00Z", "schwab", schwab_fake=fake)
        self.assertEqual(first["status"], "ok")
        second = self.get("AAPL", "1d", "2026-12-14", "2026-12-14", "schwab", schwab_fake=fake)
        self.assertEqual([b["ts_ms"] for b in second["bars"]], [ms("2026-12-14T05:00:00")])

    def test_fetch_schwab_daily_reaches_past_end_for_central_stamps(self):
        fake = SchwabFake(daily_hour=6)
        client = self.schwab_client(fake)

        async def go():
            try:
                # [05:00Z, 05:30Z): the Dec 14 bar keys to 05:00Z but Schwab stamps it 06:00Z, after this end
                return await history.fetch_schwab("AAPL", "1d", ms("2026-12-14T05:00:00"), ms("2026-12-14T05:30:00"),
                                                  client=client)
            finally:
                await client.aclose()

        bars = asyncio.run(go())
        self.assertEqual([b["ts_ms"] for b in bars], [ms("2026-12-14T05:00:00")])


class SchwabCoverageTests(HistoryCase):
    """Finding 3a: a clamped or empty Schwab answer must not mark the whole requested range as covered."""

    def test_depth_clamp_covers_only_from_first_returned_bar(self):
        earliest = ms("2026-10-28T12:00:00")  # outside the 1m depth floor relative to NOW
        fake = SchwabFake(earliest=earliest)
        self.get("AAPL", "1m", "2026-10-28T00:00:00Z", "2026-10-29T00:00:00Z", "schwab", schwab_fake=fake,
                 extended=True)
        self.assertEqual(history.read_coverage(self.db, "AAPL", "1m", "schwab"),
                         [(earliest, ms("2026-10-29T00:00:00"))])

    def test_empty_schwab_answer_is_not_cached_as_covered(self):
        fake = SchwabFake(earliest=ms("2030-01-01T00:00:00"))  # Schwab returns no candles at all
        first = self.get("AAPL", "1m", "2026-12-14T14:30:00Z", "2026-12-14T15:30:00Z", "schwab", schwab_fake=fake)
        self.assertEqual(first["bars"], [])
        self.assertEqual(history.read_coverage(self.db, "AAPL", "1m", "schwab"), [])
        self.get("AAPL", "1m", "2026-12-14T14:30:00Z", "2026-12-14T15:30:00Z", "schwab", schwab_fake=fake)
        self.assertEqual(len(fake.requests), 2)  # asked again instead of trusting a poisoned empty range

    def test_inside_depth_covers_the_whole_gap(self):
        lo, hi = ms("2026-12-14T14:30:00"), ms("2026-12-14T15:30:00")
        bars = [{"ts_ms": lo + 10 * 60_000}]
        self.assertEqual(history._schwab_covered("1m", lo, hi, bars, NOW), (lo, hi))
        self.assertIsNone(history._schwab_covered("1m", lo, hi, [], NOW))


class SafeNextTests(unittest.TestCase):
    """Finding 4: the Bearer key may only follow next_url to the aggregates path on the default port."""

    def test_rejects_userinfo_port_foreign_path_and_traversal(self):
        for url in ("https://user:pass@api.massive.com/v2/aggs/x?cursor=1",
                    "https://user@api.massive.com/v2/aggs/x?cursor=1",
                    "https://api.massive.com:8443/v2/aggs/x?cursor=1",
                    "https://api.massive.com:notaport/v2/aggs/x",
                    "https://api.massive.com/v1/other?cursor=1",
                    "https://api.massive.com/v2/aggs/../../v1/other?cursor=1",
                    "https://api.massive.com/v2/aggs/%2e%2e/%2E%2E/v1/other",
                    "http://api.massive.com/v2/aggs/x",
                    "https://evil.example/v2/aggs/x"):
            with self.subTest(url=url):
                self.assertIsNone(massive_data._safe_next(url))

    def test_strips_key_params_and_rebuilds_from_hostname(self):
        out = massive_data._safe_next("https://API.massive.com:443/v2/aggs/ticker/AAPL/range/1/day/1/2"
                                      "?cursor=abc&apiKey=SECRET&api_key=SECRET2&APIKEY=SECRET3")
        self.assertEqual(out, "https://api.massive.com/v2/aggs/ticker/AAPL/range/1/day/1/2?cursor=abc")

    def test_ticker_cannot_be_a_dot_segment(self):
        for bad in (".", "..", ".A", "-A", ":A"):
            with self.subTest(ticker=bad):
                self.assertIsNone(massive_data._TICKER.fullmatch(bad))
        for good in ("AAPL", "BRK.B", "X:BTCUSD", "I:SPX"):
            self.assertIsNotNone(massive_data._TICKER.fullmatch(good))

    def test_aggregates_reject_dot_ticker_without_request(self):
        seen = []
        client = massive_data.MassiveClient(transport=httpx.MockTransport(lambda r: seen.append(r)), key="k" * 20)
        with self.assertRaises(massive_data.MassiveError):
            asyncio.run(client.aggregates("..", 1, "day", 1, 2))
        self.assertEqual(seen, [])

    def test_history_rejects_dot_symbols(self):
        for bad in ("..", ".", "-", ".AAPL"):
            with self.subTest(symbol=bad), self.assertRaises(history.HistoryError):
                history._validate(bad, "1d", "2026-12-14", "2026-12-14", "auto")
        self.assertEqual(history._validate("brk.b", "1d", "2026-12-14", "2026-12-14", "auto")[0], "BRK.B")

    def test_pagination_stops_at_unsafe_next_url(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={"status": "OK", "results": [],
                                             "next_url": "https://api.massive.com:8443/v2/aggs/x?cursor=1"})

        client = massive_data.MassiveClient(transport=httpx.MockTransport(handler), key="k" * 20)

        async def go():
            try:
                return await client.aggregates("AAPL", 1, "day", 1, 2)
            finally:
                await client.aclose()

        body = asyncio.run(go())
        self.assertTrue(body["truncated"])
        self.assertEqual(len(requests), 1)


class CoalescedCleanupTests(unittest.TestCase):
    """Finding 11: a finished task must leave _inflight even if every caller was cancelled first."""

    def test_cancelled_callers_do_not_leak_inflight_entries(self):
        key = ("review-fixes-b", "cancelled-callers")

        async def main():
            gate = asyncio.Event()

            async def work():
                await gate.wait()
                return 1

            caller = asyncio.create_task(history._coalesced(key, work))
            await asyncio.sleep(0)
            self.assertIn(key, history._inflight)
            caller.cancel()
            with suppress(asyncio.CancelledError):
                await caller
            gate.set()
            for _ in range(5):
                await asyncio.sleep(0)

        try:
            asyncio.run(main())
            self.assertNotIn(key, history._inflight)
        finally:
            history._inflight.pop(key, None)

    def test_completed_call_still_returns_and_cleans_up(self):
        key = ("review-fixes-b", "normal")

        async def main():
            async def work():
                return 42
            result = await history._coalesced(key, work)
            await asyncio.sleep(0)
            return result

        self.assertEqual(asyncio.run(main()), 42)
        self.assertNotIn(key, history._inflight)


if __name__ == "__main__":
    unittest.main()
