"""stocks.tape (scrolling ticker tape): Schwab first, Webull fallback, bad-symbol isolation, caching.
Mocks only; no network."""

import pytest

from backend import stocks
from backend.webull import WebullError

NOW_MS = 1_765_900_000_000


@pytest.fixture(autouse=True)
def clean_caches():
    stocks._tape_cache.clear()
    stocks._tape_bad.clear()
    yield
    stocks._tape_cache.clear()
    stocks._tape_bad.clear()


def snapshot(symbol, price, previous):
    return {"symbol": symbol, "price": price, "last_trade_time": NOW_MS, "pre_close": previous}


def fake_webull(known, calls):
    def request(path, params, body=None, *, paper=False):
        wanted = params["symbols"].split(",")
        calls.append(wanted)
        if any(symbol not in known for symbol in wanted):
            raise WebullError("invalid")  # Webull fails the whole batch on one unknown ticker
        return [snapshot(symbol, *known[symbol]) for symbol in wanted]
    return request


def test_schwab_items_keep_request_order_and_compute_change(monkeypatch):
    monkeypatch.setattr(stocks, "_schwab_tape", lambda symbols: {
        "QQQ": dict(symbol="QQQ", last=110.0, previous=100.0, change=10.0, percent=10.0, time=NOW_MS, delayed=False, source="schwab"),
        "SPY": dict(symbol="SPY", last=99.0, previous=100.0, change=-1.0, percent=-1.0, time=NOW_MS, delayed=False, source="schwab"),
    })
    monkeypatch.setattr(stocks, "_market_request", lambda *a, **k: pytest.fail("Webull must not be called"))
    result = stocks.tape(["SPY", "QQQ"])
    assert [item["symbol"] for item in result["items"]] == ["SPY", "QQQ"]


def test_webull_fallback_skips_unknown_symbol_and_remembers_it(monkeypatch):
    calls = []
    monkeypatch.setattr(stocks, "_schwab_tape", lambda symbols: {})
    monkeypatch.setattr(stocks, "_market_request", fake_webull({"SPY": (101.0, 100.0), "AAPL": (198.0, 200.0)}, calls))
    result = stocks.tape(["SPY", "ZZZZQ", "AAPL"])
    items = {item["symbol"]: item for item in result["items"]}
    assert list(items) == ["SPY", "AAPL"]
    assert items["SPY"]["change"] == 1.0 and items["SPY"]["percent"] == 1.0 and items["SPY"]["source"] == "webull"
    assert items["AAPL"]["change"] == -2.0
    assert "ZZZZQ" in stocks._tape_bad
    calls.clear()
    stocks._tape_cache.clear()
    stocks.tape(["SPY", "ZZZZQ", "AAPL"])
    assert calls == [["SPY", "AAPL"]]  # the unknown ticker no longer breaks the batch


def test_outage_does_not_mark_symbols_bad(monkeypatch):
    def down(*args, **kwargs):
        raise OSError("network down")
    monkeypatch.setattr(stocks, "_schwab_tape", lambda symbols: {})
    monkeypatch.setattr(stocks, "_market_request", down)
    assert stocks.tape(["SPY", "QQQ"]) == {"items": []}
    assert stocks._tape_bad == {}


def test_result_is_cached_briefly(monkeypatch):
    calls = []
    monkeypatch.setattr(stocks, "_schwab_tape", lambda symbols: calls.append(symbols) or {})
    monkeypatch.setattr(stocks, "_market_request", fake_webull({"SPY": (101.0, 100.0)}, []))
    stocks.tape(["SPY"])
    stocks.tape(["SPY"])
    assert len(calls) == 1


def test_change_rejects_missing_or_nonpositive_prices():
    assert stocks._change(101.0, 100.0) == (1.0, 1.0)
    assert stocks._change(101.0, None) == (None, None)
    assert stocks._change(101.0, 0) == (None, None)
    assert stocks._change(float("nan"), 100.0) == (None, None)
