"""stocks.details: Schwab Level 1 on the inspector quote. Mocks only: fake Webull snapshot, fake Schwab client
served through the real sync bridge (Resolver.run_sync onto a background event loop)."""

import asyncio
import threading

import pytest

from backend import data_source, schwab, stocks
from backend.webull import WebullError

NOW_MS = 1_765_900_000_000
PREVIOUS = 99.5
WEBULL_KEYS = {"price", "previous", "time"}


class FakeClient:
    def __init__(self, rows=None, error=None, state="ok", delay=0.0):
        self.rows, self.error, self._state, self.delay = rows, error, state, delay
        self.calls = []

    def state(self):
        return self._state

    async def level_one_quotes(self, symbols):
        self.calls.append(list(symbols))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.rows if self.rows is not None else {}


def l1_row(symbol="AAPL", **overrides):
    row = {"symbol": symbol, "bid": 100.0, "ask": 100.1, "bid_size": 300, "ask_size": 200, "last": 100.05,
           "quote_time_ms": NOW_MS, "recv_ts_ms": NOW_MS + 40, "source": "Schwab", "trade_time_ms": NOW_MS - 500,
           "volume": 1234, "delayed": False, "asset_type": "EQUITY"}
    row.update(overrides)
    return row


def webull_rows(symbol="AAPL"):
    return [{"symbol": symbol, "price": "100.02", "last_trade_time": str(NOW_MS - 1000), "pre_close": str(PREVIOUS)}]


@pytest.fixture
def loop():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield loop
    asyncio.run_coroutine_threadsafe(asyncio.sleep(0.05), loop).result(2)  # let cancelled calls unwind
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.close()


@pytest.fixture
def env(monkeypatch, loop):
    """Returns setup(client, webull=rows|Exception): installs a bound resolver and fake Webull."""
    monkeypatch.setenv("INVEST_DATA_SOURCE", "auto")
    monkeypatch.setattr(stocks, "listings", lambda: {"AAPL": "Apple Inc."})
    monkeypatch.setattr(stocks, "_l1_cache", {})
    webull_calls = []

    def setup(client, webull=None):
        resolver = data_source.Resolver(client_factory=lambda: client)
        resolver.bind_loop(loop)
        data_source.set_resolver(resolver)
        monkeypatch.setattr(schwab, "get_client", lambda: client)

        def request(path, params, body=None, *, paper=False):
            webull_calls.append(params)
            if isinstance(webull, Exception):
                raise webull
            return webull if webull is not None else webull_rows()
        monkeypatch.setattr(stocks, "_market_request", request)
        return resolver

    setup.webull_calls = webull_calls
    yield setup
    data_source.set_resolver(None)


def test_schwab_ok_adds_all_level_one_fields_and_spread(env):
    client = FakeClient({"AAPL": l1_row()})
    env(client)
    quote = stocks.details("AAPL", False)["quote"]
    assert (quote["price"], quote["previous"], quote["time"]) == (100.02, PREVIOUS, NOW_MS - 1000)
    assert {key: quote[key] for key in stocks.L1_FIELDS} == {
        "bid": 100.0, "ask": 100.1, "bid_size": 300, "ask_size": 200, "last": 100.05,
        "quote_time_ms": NOW_MS, "recv_ts_ms": NOW_MS + 40}
    assert quote["delayed"] is False and quote["source"] == "schwab"
    assert quote["spread"] == pytest.approx(0.1)
    assert quote["spread_bps"] == pytest.approx(0.1 / 100.05 * 10_000, abs=1e-3)
    assert set(quote) == WEBULL_KEYS | set(stocks.L1_FIELDS) | {"delayed", "source", "spread", "spread_bps"}
    assert client.calls == [["AAPL"]]


@pytest.mark.parametrize("bid, ask", [(100.2, 100.1), (100.1, 100.1), (None, 100.1), (100.0, None), (0.0, 100.1),
                                      (float("nan"), 100.1)])
def test_crossed_locked_or_one_sided_quote_has_no_spread(env, bid, ask):
    env(FakeClient({"AAPL": l1_row(bid=bid, ask=ask)}))
    quote = stocks.details("AAPL", False)["quote"]
    assert "spread" not in quote and "spread_bps" not in quote
    assert quote["source"] == "schwab"
    assert all(value is None or value == value for value in quote.values())  # NaN never reaches the JSON


@pytest.mark.parametrize("client", [
    FakeClient(state="needs_login"),
    FakeClient(state="unconfigured"),
    FakeClient(error=schwab.SchwabError("Schwab authorization expired.", 401)),
    FakeClient(error=RuntimeError("boom")),
    FakeClient(rows={}),
], ids=["needs_login", "unconfigured", "http_401", "error", "missing_symbol"])
def test_schwab_unavailable_falls_back_with_original_keys(env, client):
    env(client)
    result = stocks.details("AAPL", False)
    assert result["quote"] == {"price": 100.02, "previous": PREVIOUS, "time": NOW_MS - 1000, "source": "webull"}
    assert result["name"] == "Apple Inc."
    if client._state != "ok":
        assert client.calls == []  # blocked before any network call


def test_schwab_timeout_falls_back_within_hard_cap(env, monkeypatch):
    monkeypatch.setattr(stocks, "L1_TIMEOUT", 0.2)
    resolver = env(FakeClient({"AAPL": l1_row()}, delay=5.0))
    quote = stocks.details("AAPL", False)["quote"]
    assert quote["source"] == "webull" and set(quote) == WEBULL_KEYS | {"source"}
    assert resolver.cooldown()[0] == "unavailable"


def test_no_bound_loop_falls_back(env):
    resolver = env(FakeClient({"AAPL": l1_row()}))
    resolver.bind_loop(None)
    assert stocks.details("AAPL", False)["quote"]["source"] == "webull"


def test_webull_override_mode_skips_schwab(env, monkeypatch):
    client = FakeClient({"AAPL": l1_row()})
    env(client)
    monkeypatch.setenv("INVEST_DATA_SOURCE", "webull")
    assert stocks.details("AAPL", False)["quote"]["source"] == "webull"
    assert client.calls == []


def test_delayed_flag_and_quote_time_pass_through(env):
    stale = NOW_MS - 15 * 60_000
    env(FakeClient({"AAPL": l1_row(delayed=True, quote_time_ms=stale)}))
    quote = stocks.details("AAPL", False)["quote"]
    assert quote["delayed"] is True and quote["quote_time_ms"] == stale


def test_webull_failure_with_schwab_success_omits_previous(env):
    env(FakeClient({"AAPL": l1_row()}), webull=WebullError("unconfigured"))
    quote = stocks.details("AAPL", False)["quote"]
    assert "previous" not in quote
    assert quote["price"] == 100.05 and quote["time"] == NOW_MS - 500  # Schwab last and trade time
    assert quote["source"] == "schwab" and quote["spread"] == pytest.approx(0.1)


def test_webull_failure_and_schwab_without_last_gives_no_quote(env):
    env(FakeClient({"AAPL": l1_row(last=None)}), webull=WebullError("unconfigured"))
    assert stocks.details("AAPL", False)["quote"] is None


def test_both_sources_fail_gives_no_quote(env):
    env(FakeClient(error=RuntimeError("down")), webull=WebullError("unconfigured"))
    assert stocks.details("AAPL", False) == {"symbol": "AAPL", "name": "Apple Inc.", "quote": None}


def test_one_second_cache_limits_schwab_calls(env, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(stocks, "monotonic", lambda: clock[0])
    client = FakeClient({"AAPL": l1_row(), "MSFT": l1_row("MSFT")})
    env(client)
    stocks.details("AAPL", False)
    clock[0] += 0.5
    stocks.details("AAPL", False)
    assert client.calls == [["AAPL"]]
    stocks.details("MSFT", False)  # other symbols are cached separately
    assert client.calls == [["AAPL"], ["MSFT"]]
    clock[0] += 0.6  # AAPL entry is now older than 1 s
    stocks.details("AAPL", False)
    assert client.calls == [["AAPL"], ["MSFT"], ["AAPL"]]
    assert len(env.webull_calls) == 4  # Webull path is unchanged (not cached)


def test_cached_failure_is_not_retried_within_ttl(env, monkeypatch):
    clock = [50.0]
    monkeypatch.setattr(stocks, "monotonic", lambda: clock[0])
    client = FakeClient(error=schwab.SchwabError("Schwab authorization failed.", 401))  # no resolver cooldown
    resolver = env(client)
    stocks.details("AAPL", False)
    assert resolver.cooldown() is None
    clock[0] += 0.9
    assert stocks.details("AAPL", False)["quote"]["source"] == "webull"
    assert len(client.calls) == 1


def ranged(day=(98.0, 101.0), year=(60.0, 120.0)):
    return l1_row(ranges={"day": day, "year": year})


def test_day_and_year_ranges_of_the_quote(env):
    env(FakeClient({"AAPL": ranged()}))
    assert stocks.details("AAPL", False)["quote"]["ranges"] == {"day": [98.0, 101.0], "year": [60.0, 120.0]}


def test_the_day_comes_from_the_snapshot_that_gives_the_price(env):
    env(FakeClient({"AAPL": ranged()}), webull=[{**webull_rows()[0], "low": "99.10", "high": "100.70"}])
    assert stocks.details("AAPL", False)["quote"]["ranges"] == {"day": [99.1, 100.7], "year": [60.0, 120.0]}


def test_webull_alone_still_gives_the_day(env):
    env(FakeClient(state="needs_login"), webull=[{**webull_rows()[0], "low": "99.10", "high": "100.70"}])
    assert stocks.details("AAPL", False)["quote"]["ranges"] == {"day": [99.1, 100.7]}


@pytest.mark.parametrize("pair", [(0.0, 0.0), (0.0, 101.0), (None, 101.0), (98.0, None), (101.0, 98.0),
                                  (98.0, float("inf")), (float("nan"), 101.0)])
def test_an_unknown_range_is_left_out(env, pair):
    env(FakeClient({"AAPL": ranged(day=pair)}))
    assert stocks.details("AAPL", False)["quote"]["ranges"] == {"year": [60.0, 120.0]}
    stocks._l1_cache.clear()
    env(FakeClient({"AAPL": ranged(day=pair, year=pair)}), webull=[{**webull_rows()[0], "low": "x", "high": "100"}])
    assert "ranges" not in stocks.details("AAPL", False)["quote"]


def test_sandbox_prices_get_no_production_range(env):
    env(FakeClient({"AAPL": ranged()}))
    assert "ranges" not in stocks.details("AAPL", True)["quote"]


def test_schwab_quote_ranges_reach_level_one():
    entry = {"symbol": "AAPL", "quote": {"lowPrice": 98.0, "highPrice": 101.0, "52WeekLow": 60.0, "52WeekHigh": 120.0}}
    row = schwab.level_one(schwab.normalize_quote(entry, NOW_MS))
    assert row["ranges"] == {"day": (98.0, 101.0), "year": (60.0, 120.0)}
    assert schwab.level_one(schwab.normalize_quote({"symbol": "AAPL", "quote": {}}, NOW_MS))["ranges"] == {
        "day": (None, None), "year": (None, None)}
