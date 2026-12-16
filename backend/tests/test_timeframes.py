from datetime import UTC, date, datetime
import unittest

from backend.overview import market_session
from backend.timeframes import aggregate_candles, session_bounds, trading_bounds


def minute(stamp, price=100, session="RTH"):
    return {
        "session": session,
        "candle": {
            "timestamp": stamp,
            "open": price,
            "high": price,
            "low": price,
            "close": price,
            "volume": 1,
        },
    }


class ExchangeCalendarTests(unittest.TestCase):
    def test_multiple_years_holidays_and_2027_early_close(self):
        self.assertIsNone(session_bounds(date(2025, 12, 25)))
        self.assertIsNone(session_bounds(date(2026, 11, 26)))
        self.assertIsNone(session_bounds(date(2027, 11, 25)))
        opened, closed = session_bounds(date(2027, 11, 26))
        self.assertEqual(opened, datetime(2027, 11, 26, 14, 30, tzinfo=UTC))
        self.assertEqual(closed, datetime(2027, 11, 26, 18, 0, tzinfo=UTC))
        self.assertIs(opened.tzinfo, UTC)
        self.assertEqual(market_session(datetime(2027, 1, 4, 15, 0, tzinfo=UTC)), "RTH")

    def test_dst_changes_utc_session_without_changing_wall_clock(self):
        before = session_bounds(date(2027, 3, 12))
        after = session_bounds(date(2027, 3, 15))
        self.assertEqual(before[0], datetime(2027, 3, 12, 14, 30, tzinfo=UTC))
        self.assertEqual(after[0], datetime(2027, 3, 15, 13, 30, tzinfo=UTC))
        self.assertEqual(before[1], datetime(2027, 3, 12, 21, 0, tzinfo=UTC))
        self.assertEqual(after[1], datetime(2027, 3, 15, 20, 0, tzinfo=UTC))

    def test_extended_sessions_weekend_and_overnight(self):
        monday = datetime(2027, 3, 15, 0, 0, tzinfo=UTC)
        self.assertEqual(
            trading_bounds(monday, "OVN"),
            (datetime(2027, 3, 15, 0, 0, tzinfo=UTC), datetime(2027, 3, 15, 8, 0, tzinfo=UTC)),
        )
        saturday = datetime(2027, 3, 13, 6, 0, tzinfo=UTC)
        self.assertIsNone(trading_bounds(saturday, "OVN"))
        regular = datetime(2027, 3, 15, 14, 0, tzinfo=UTC)
        self.assertEqual(trading_bounds(regular, "PRE")[0], datetime(2027, 3, 15, 8, 0, tzinfo=UTC))
        self.assertEqual(trading_bounds(regular, "ATH")[1], datetime(2027, 3, 16, 0, 0, tzinfo=UTC))

    def test_early_close_and_bucket_edges(self):
        rows = [
            minute("2027-11-26T17:30:00Z", 10),
            minute("2027-11-26T17:59:00Z", 20),
            minute("2027-11-26T18:00:00Z", 30),
        ]
        result = aggregate_candles(rows, "1h", datetime(2027, 11, 26, 18, 0, tzinfo=UTC))
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["candle"]["timestamp"], "2027-11-26T17:30:00Z")
        self.assertEqual(result[0]["candle"]["close"], 20)
        self.assertEqual(result[0]["expected_minutes"], 30)
        self.assertEqual(result[0]["observed_minutes"], 2)
        self.assertTrue(result[0]["ended"])

    def test_unsupported_dates_fail_closed(self):
        self.assertIsNone(session_bounds(date.max))
        self.assertIsNone(session_bounds(date.min))


if __name__ == "__main__":
    unittest.main()
