"""Controlled Webull requests, authentication failures, normalized storage and archive isolation."""

from datetime import UTC, datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, MagicMock
import os

from backend import webull
from backend.market_bars import store_bars
from backend.main import market_history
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
        bars = [dict(time=f"2026-11-09T14:{i}:00Z", open="100", high="103", low="99",
                     close="102", volume="350", trading_session="RTH") for i in (32, 31, 30)]
        response.read.return_value = json.dumps({"result": [{"symbol": "AAPL", "result": bars}]}).encode()
        assert webull.stock_minutes("AAPL", "RTH") == bars
        sent = client.return_value.request.call_args
        assert sent.args == ("POST", "/market-data/stocks/bars/list")
        assert json.loads(sent.kwargs["body"])["timespan"] == "M1"
        headers = sent.kwargs["headers"]
        assert headers["x-signature"] == webull.signed_headers(
            webull.BARS, {}, "fixture", "fixture", headers["x-timestamp"],
            headers["x-signature-nonce"], sent.kwargs["body"])["x-signature"]
        with patch.dict(os.environ, WEBULL_PAPER_API_KEY="paper-fixture", WEBULL_PAPER_API_SECRET="paper-secret",
                        WEBULL_PAPER_ACCESS_TOKEN=""):
            response.read.side_effect = [b'[{"account_id":"private-test-id"}]', response.read.return_value]
            result = webull.check_paper()
            response.read.side_effect = None
            assert result["accounts"] == {"status": "ok", "count": 1}
            assert result["bars"]["count"] == 3 and "private-test-id" not in str(result)
            assert client.call_args.args[0] == "api.sandbox.webull.com"
            account, history = client.return_value.request.call_args_list[-2:]
            assert account.args == ("GET", "/trading/accounts/list")
            for call in (account, history):
                h = call.kwargs["headers"]
                assert h["host"] == webull.PAPER_HOST and h["x-app-key"] == "paper-fixture"
                assert "x-access-token" not in h
            with patch.dict(os.environ, WEBULL_PAPER_API_KEY=""):
                assert webull.check_paper()["accounts"]["status"] == "unconfigured"
                assert client.return_value.request.call_args == history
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
    assert store_bars(db, "AAPL", bars, "fixture") == 3
    assert store_bars(db, "AAPL", bars, "fixture") == 0
    chart, _ = market_history(db, "AAPL", "1m")
    assert len(chart) == 4 and chart[0]["candle"]["volume"] == 350
    assert chart[0]["candle"]["close"] == 102 and chart[-1]["candle"]["close"] == 101.25
    settings = dict(timestamp=start.replace(minute=32))
    manual = create_snapshot(db, SnapshotRequest(**settings, chart_session="RTH"), "Webull")
    frozen = create_snapshot(db, SnapshotRequest(**settings), "Webull")
    assert manual["facts"]["market_data"] == "retrospective" and manual["facts"]["close"] == 102
    assert frozen["facts"]["close"] == 101.25
    print("PASS: signed bars request, idempotent cache, OHLCV precedence and decision-time isolation.")
    print("PASS: controlled snapshot, token storage, denial, outage, rate limit, malformed data and separate archive evidence.")


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        check(Path(directory) / "test.sqlite3")
