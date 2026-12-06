"""Controlled Webull requests, authentication failures, normalized storage and archive isolation."""

from datetime import UTC, datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, MagicMock
import os

from backend import webull
from backend.decisions import SnapshotRequest, create_snapshot
from backend.observations import initialize_database, record_observation
from backend.replay import recorded_symbols, replay_step
from scripts.verify_webull import save_token

start = datetime(2026, 11, 9, 14, 30, tzinfo=UTC)
end = start.replace(hour=15)
rows = [{"symbol": "AAPL", "price": "101.25", "last_trade_time": int(start.timestamp()*1000), "volume": "1234"}]


def check(db):
    client = MagicMock()
    response = client.return_value.getresponse.return_value
    response.status = 200
    response.read.return_value = json.dumps(rows).encode()
    with patch.dict(os.environ, WEBULL_API_KEY="fixture", WEBULL_API_SECRET="fixture", WEBULL_ACCESS_TOKEN="fixture"), \
            patch.object(webull, "HTTPSConnection", client):
        msg = webull.snapshot("AAPL")
        assert msg["price"] == 101.25 and msg["day_volume"] == 1234
        sent = client.return_value.request.call_args
        assert sent.args == ("GET", "/market-data/stocks/snapshots/list?category=US_STOCK&symbols=AAPL")
        assert sent.kwargs["headers"]["x-access-token"] == "fixture"
        for code, body, status in [(401, b"x-access-token", "token"), (403, b"MARKET_DATA_NOT_SUBSCRIBED", "subscription"),
                                   (429, b"", "limited"), (503, b"", "unavailable"), (200, b"[]", "empty"),
                                   (200, b"invalid", "invalid")]:
            response.status, response.read.return_value = code, body
            try:
                webull.snapshot("AAPL")
            except webull.WebullError as error:
                assert error.status == status
            else:
                raise AssertionError(status)
    local = db.with_suffix(".env")
    local.write_bytes(b"OTHER=unchanged\r\nWEBULL_ACCESS_TOKEN=old\r\n")
    save_token("fixture", local)
    assert local.read_bytes() == b"OTHER=unchanged\r\nWEBULL_ACCESS_TOKEN=fixture\r\n"
    initialize_database(db)
    for minute in range(4):
        clock = start.replace(minute=30+minute)
        message = dict(msg, time=int(clock.timestamp()*1000))
        record_observation(db, message, clock)
        cursor = record_observation(db, dict(message, price=42), clock, source="yahoo_finance")
    assert len(recorded_symbols(db)) == 2
    for source, expected in [("webull", 101.25), ("yahoo_finance", 42)]:
        frame = replay_step(db, "AAPL", start, end, "1m", None, None, source=source)
        assert frame["candles"][0]["candle"]["close"] == expected
    snap = create_snapshot(db, SnapshotRequest(timestamp=start.replace(minute=32),
                           replay=dict(start=start, cursor=cursor, through_id=cursor)), "Webull")
    assert snap["facts"]["close"] == 42 and "archive" in snap["facts"]["market_source"]
    print("PASS: controlled snapshot, token storage, denial, outage, rate limit, malformed data and separate archive evidence.")


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        check(Path(directory) / "test.sqlite3")
