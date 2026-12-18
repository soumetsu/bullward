"""Controlled Webull requests, authentication failures and normalized storage."""

from datetime import UTC, datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import os

from backend.live_feed import SYMBOL
from backend import webull
from backend.market_bars import store_bars
from backend.main import market_history
from backend.decisions import SnapshotRequest, create_snapshot
from backend.observations import initialize_database, record_observation
from backend.replay import recorded_symbols, replay_step
from scripts.verify_webull import save_token

start = datetime(2026, 11, 9, 14, 30, tzinfo=UTC)
end = start.replace(hour=15)
rows = [{"symbol": SYMBOL, "price": "101.25", "last_trade_time": int(start.timestamp()*1000), "volume": "1234"}]


class Upstream:
    """Controlled Webull host behind the pooled httpx client: records requests, replays queued replies."""

    def __init__(self):
        self.requests, self.replies, self.default = [], [], (200, json.dumps(rows).encode())

    def handle(self, request):
        self.requests.append(request)
        status, body = self.replies.pop(0) if self.replies else self.default
        return webull.httpx.Response(status, content=body)


def check(db):
    upstream = Upstream()
    webull.install_http_transport(webull.httpx.MockTransport(upstream.handle))
    try:
        bars = check_http(upstream)
    finally:
        webull.install_http_transport(None)
        webull.close_http_client()
    return check_storage(db, bars)


def check_http(upstream):
    with patch.dict(os.environ, WEBULL_API_KEY="fixture", WEBULL_API_SECRET="fixture", WEBULL_ACCESS_TOKEN="fixture"):
        msg = webull.snapshot(SYMBOL)
        assert msg["price"] == 101.25 and msg["day_volume"] == 1234
        sent = upstream.requests[-1]
        assert (sent.method, sent.url.path, dict(sent.url.params)) == (
            "GET", "/market-data/stocks/snapshots/list", {"category": "US_STOCK", "symbols": SYMBOL})
        assert sent.headers["x-access-token"] == "fixture"
        bars = [dict(time=f"2026-11-09T14:{i}:00Z", open="100", high="103", low="99",
                     close="102", volume="350", trading_session="RTH") for i in (32, 31, 30)]
        upstream.default = (200, json.dumps({"result": [{"symbol": SYMBOL, "result": bars}]}).encode())
        assert webull.stock_minutes(SYMBOL, "RTH") == bars
        sent = upstream.requests[-1]
        assert (sent.method, sent.url.path) == ("POST", "/market-data/stocks/bars/list")
        body = sent.content
        assert json.loads(body)["timespan"] == "M1"
        assert sent.headers["x-signature"] == webull.signed_headers(
            webull.BARS, {}, "fixture", "fixture", sent.headers["x-timestamp"],
            sent.headers["x-signature-nonce"], body)["x-signature"]
        with patch.dict(os.environ, WEBULL_PAPER_API_KEY="paper-fixture", WEBULL_PAPER_API_SECRET="paper-secret",
                        WEBULL_PAPER_ACCESS_TOKEN=""):
            upstream.replies = [(200, b'[{"account_id":"private-test-id"}]')]
            before = len(upstream.requests)
            result = webull.check_paper(SYMBOL)
            assert result["accounts"] == {"status": "ok", "count": 1}
            assert result["bars"]["count"] == 3 and "private-test-id" not in str(result)
            account, history = upstream.requests[before:before + 2]
            assert account.url.host == webull.PAPER_HOST and history.url.host == webull.PAPER_HOST
            assert (account.method, account.url.path) == ("GET", "/trading/accounts/list")
            for call in (account, history):
                assert call.headers["host"] == webull.PAPER_HOST and call.headers["x-app-key"] == "paper-fixture"
                assert "x-access-token" not in call.headers
            with patch.dict(os.environ, WEBULL_PAPER_API_KEY=""):
                count = len(upstream.requests)
                assert webull.check_paper(SYMBOL)["accounts"]["status"] == "unconfigured"
                assert len(upstream.requests) == count  # no request without credentials
        for code, body, status in [(401, b"x-access-token", "token"), (403, b"MARKET_DATA_NOT_SUBSCRIBED", "subscription"),
                                   (429, b"", "limited"), (503, b"", "unavailable"), (200, b"[]", "empty"),
                                   (200, b"invalid", "invalid")]:
            upstream.replies = [(code, body)]
            try:
                webull.snapshot(SYMBOL)
            except webull.WebullError as error:
                assert error.status == status, (status, error.status)
            else:
                raise AssertionError(status)
    return bars


def check_storage(db, bars):
    msg = webull.normalize_snapshot(rows, SYMBOL)
    local = db.with_suffix(".env")
    local.write_bytes(b"OTHER=unchanged\r\nWEBULL_ACCESS_TOKEN=old\r\n")
    save_token("fixture", local)
    assert local.read_bytes() == b"OTHER=unchanged\r\nWEBULL_ACCESS_TOKEN=fixture\r\n"
    initialize_database(db)
    for minute in range(4):
        clock = start.replace(minute=30+minute)
        record_observation(db, dict(msg, time=int(clock.timestamp()*1000)), clock)
    assert len(recorded_symbols(db)) == 1
    frame = replay_step(db, SYMBOL, start, end, "1m", None, None, source="webull")
    assert frame["candles"][0]["candle"]["close"] == 101.25
    assert store_bars(db, SYMBOL, bars, "fixture") == 3
    assert store_bars(db, SYMBOL, bars, "fixture") == 0
    chart, _ = market_history(db, SYMBOL, "1m")
    assert len(chart) == 4 and chart[0]["candle"]["volume"] == 350
    assert chart[0]["candle"]["close"] == 102 and chart[-1]["candle"]["close"] == 101.25
    settings = dict(timestamp=start.replace(minute=32))
    manual = create_snapshot(db, SnapshotRequest(**settings, chart_session="RTH"), "Webull")
    frozen = create_snapshot(db, SnapshotRequest(**settings), "Webull")
    assert manual["facts"]["market_data"] == "retrospective" and manual["facts"]["close"] == 102
    assert frozen["facts"]["close"] == 101.25
    print("PASS: signed bars request, idempotent cache, OHLCV precedence and decision-time isolation.")
    print("PASS: controlled snapshot, token storage, denial, outage, rate limit and malformed data.")


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        check(Path(directory) / "test.sqlite3")
