"""Regression tests for the Wave 8 analyzer review findings (backend/analyzer.py, backend/analyzer_routes.py and the
local-origin guard in backend/main.py). Each test reproduces one reviewed defect and fails on the pre-fix code.

Offline: every data source and the Tier 2 model are fakes (see test_analyzer.Fakes); no network, no model calls.
"""

from __future__ import annotations

import asyncio
import math
import threading
from datetime import UTC, date, datetime, timedelta

import pytest

from backend import analyzer, analyzer_routes, exits
from backend.tests.test_analyzer import (EXPIRY, NOW, NOW_MS, Fakes, daily_bars, model_reply, option_request,
                                         option_row, run, stock_quote, stock_request)
from backend.timeframes import EASTERN


@pytest.fixture(autouse=True)
def _fresh_state():
    analyzer.clear_cache()
    yield
    analyzer.clear_cache()
    analyzer_routes.set_sources(None)


def codes(result):
    return [f["code"] for f in result["gate"]["failures"]]


def chain(**over):
    data = {"spot": 50.01, "spot_time": NOW_MS - 500, "contracts": [option_row()]}
    data.update(over)
    return data


# --------------------------------------------------------------------------- HIGH 1: cache key, TTL, what is cached

def test_cached_do_is_not_served_after_schwab_expires():
    fakes = Fakes(ask=model_reply(("do", 0.8)), model_configured=True)
    first = run(stock_request(), fakes, use_cache=True)
    assert first["results"][0]["verdict"] == "do" and first["data_status"]["schwab_state"] == "ok"
    fakes.state = "expired"
    second = run(stock_request(), fakes, use_cache=True)
    assert not any("cache" in note for note in second["notes"])
    assert second["data_status"]["schwab_state"] == "expired"
    assert fakes.calls["ask"] == 2 and fakes.calls["quotes"] == 2


def test_cached_do_is_not_served_once_its_quote_leaves_the_freshness_gate():
    """The quote is 0.5 s old at NOW; 5 s later it is 5.5 s old, past the 5 s stock gate: no cached "do"."""
    fakes = Fakes(ask=model_reply(("do", 0.8)), model_configured=True)
    assert run(stock_request(), fakes, use_cache=True)["results"][0]["verdict"] == "do"
    fakes.now = NOW + timedelta(seconds=1)
    assert any("cache" in n for n in run(stock_request(), fakes, use_cache=True)["notes"])   # still fresh
    fakes.now = NOW + timedelta(seconds=5)
    late = run(stock_request(), fakes, use_cache=True)
    assert not any("cache" in note for note in late["notes"])
    assert late["results"][0]["verdict"] == "wait" and "stale_quote" in codes(late["results"][0])


def test_cache_ttl_never_exceeds_the_tightest_quote_age_gate():
    from backend import risk
    assert analyzer.CACHE_TTL_SECONDS * 1000 <= min(risk.STOCK_LIMITS.max_quote_age_ms,
                                                   risk.ZERO_DTE_LIMITS.max_quote_age_ms)


def test_cache_key_includes_the_verdict_context():
    base = stock_request()
    context = {"schwab_state": "ok", "data_mode": "auto", "db": "a.sqlite3", "portfolio": "live",
               "overnight": False, "gate": "g1", "account": "acct1"}
    key = analyzer.cache_key(base, NOW, context)
    for name, value in (("schwab_state", "expired"), ("data_mode", "webull"), ("db", "b.sqlite3"),
                        ("portfolio", "other"), ("overnight", True), ("gate", "g2"), ("account", "acct2")):
        assert analyzer.cache_key(base, NOW, {**context, name: value}) != key, name


@pytest.mark.parametrize("change", ["equity", "risk_level", "gate", "overnight", "data_mode"])
def test_context_changes_miss_the_cache(change):
    fakes = Fakes(ask=model_reply(("wait", 0.5)), model_configured=True)
    gate = {"value": "g1"}
    flags = {"overnight": False, "mode": "auto"}

    def sources():
        base = fakes.sources()
        base.gate_stamp = lambda db_path: gate["value"]
        base.overnight = lambda: flags["overnight"]
        base.data_mode = lambda: flags["mode"]
        return base

    asyncio.run(analyzer.analyze(stock_request(), db_path="x", sources=sources(), use_cache=True))
    if change == "equity":
        fakes.account_data = {**fakes.account_data, "equity": 50_000.0}
    elif change == "risk_level":
        fakes.account_data = {**fakes.account_data, "risk_level": "aggressive"}
    elif change == "gate":
        gate["value"] = "g2"
    elif change == "overnight":
        flags["overnight"] = True
    else:
        flags["mode"] = "webull"
    body = asyncio.run(analyzer.analyze(stock_request(), db_path="x", sources=sources(), use_cache=True))
    assert not any("cache" in note for note in body["notes"])
    assert fakes.calls["ask"] == 2


def _raise(*_args, **_kwargs):
    raise RuntimeError("provider down")


@pytest.mark.parametrize("case", ["model_error", "source_error", "stale_state", "partial"])
def test_degraded_or_non_ok_responses_are_never_cached(case, monkeypatch):
    fakes = Fakes(ask=model_reply(("wait", 0.5)), model_configured=True)
    if case == "model_error":
        fakes.ask_fn = _raise
    elif case == "source_error":
        async def broken_news(symbol, context):
            raise RuntimeError("news down")
        fakes.news = broken_news
    elif case == "stale_state":
        old = NOW_MS - 120_000
        fakes.quote_map = {"AAPL": stock_quote(quote_time_ms=old, time=old, recv_ts_ms=old + 100)}
    else:
        monkeypatch.setattr(analyzer, "FACTS_BUDGET_SECONDS", 0.05)
        fakes.bars_delay = 1.0
    first = run(stock_request(), fakes, use_cache=True)
    second = run(stock_request(), fakes, use_cache=True)
    assert not any("cache" in note for note in second["notes"]), case
    assert fakes.calls["quotes"] == 2
    assert first["results"]


# --------------------------------------------------------------------------- HIGH 2: option spot must be positive

@pytest.mark.parametrize("spot", [0, -5.0, float("nan"), None])
def test_option_without_a_positive_spot_fails_the_gate_and_is_never_do(spot):
    fakes = Fakes(quotes={}, chain=chain(spot=spot), ask=model_reply(("do", 0.95)), model_configured=True)
    result = run(option_request(), fakes)["results"][0]
    assert "no_spot" in codes(result)
    assert result["verdict"] != "do"
    option = result["facts"]["option"]
    assert option["underlying_price"] is None and option["expected_move"] is None and option["distance_pct"] is None


def test_option_spot_falls_back_to_a_positive_last():
    fakes = Fakes(chain=chain(spot=-5.0), ask=model_reply(("do", 0.8)), model_configured=True)
    result = run(option_request(), fakes)["results"][0]
    assert "no_spot" not in codes(result)
    assert result["facts"]["option"]["underlying_price"] == 50.01


def test_option_facts_guard_spot_and_iv():
    target = {"kind": "option", "underlying": "AAPL", "expiry": EXPIRY, "strike": 51.0, "right": "call"}
    negative_spot = analyzer.option_facts(option_row(), -5.0, NOW_MS, target, NOW)
    assert negative_spot["underlying_price"] is None and negative_spot["expected_move"] is None
    assert negative_spot["moneyness"] is None
    negative_iv = analyzer.option_facts(option_row(imp_vol=-0.3), 50.0, NOW_MS, target, NOW)
    assert negative_iv["iv"] is None and negative_iv["expected_move"] is None
    good = analyzer.option_facts(option_row(), 50.0, NOW_MS, target, NOW)
    assert good["expected_move"] == pytest.approx(50.0 * 0.30 * math.sqrt(8 / 365), abs=0.01)


# --------------------------------------------------------------------------- HIGH 3: resolved stock price

@pytest.mark.parametrize("last", [None, float("nan"), 0, -1])
def test_stock_without_last_uses_mid_for_the_minimum_price_gate(last):
    quote = stock_quote(last=last, price=last, bid=3.00, ask=3.001)
    fakes = Fakes(quote=quote, ask=model_reply(("do", 0.9)), model_configured=True)
    result = run(stock_request(), fakes)["results"][0]
    assert "price_too_low" in codes(result)
    assert result["verdict"] != "do"
    assert result["facts"]["price"]["price"] == pytest.approx(3.0005)


def test_stock_with_no_positive_price_fails_with_no_price():
    quote = stock_quote(last=float("nan"), price=None, bid=None, ask=0)
    failures = analyzer.stock_gate(quote, now=NOW, avg_volume=2_000_000)
    assert "no_price" in [f["code"] for f in failures]


def test_resolve_price_order():
    assert analyzer.resolve_price({"last": 10, "bid": 9, "ask": 11}) == (10.0, "last")
    assert analyzer.resolve_price({"last": None, "price": 12, "bid": 9}) == (12.0, "last")
    assert analyzer.resolve_price({"last": float("nan"), "bid": 9, "ask": 11}) == (10.0, "mid")
    assert analyzer.resolve_price({"last": -1, "bid": None, "ask": 11}) == (11.0, "ask")
    assert analyzer.resolve_price({"last": 0, "bid": 9, "ask": float("inf")}) == (9.0, "bid")
    assert analyzer.resolve_price({"last": 0, "bid": 0, "ask": -2}) == (None, None)


def test_flaw_checks_use_the_resolved_price():
    """Breakout below the prior high must be flagged even when the quote has no last (mid is used)."""
    quote = stock_quote(last=None, price=None, bid=50.00, ask=50.02)
    result = run(stock_request(reasons=["breakout"]), Fakes(quote=quote))["results"][0]
    assert any("prior day high" in flaw["text"] for flaw in result["flaws"])


# --------------------------------------------------------------------------- HIGH 4: stop and target must be > 0

def test_long_stop_below_zero_fails_with_zero_quantity():
    quote = stock_quote(last=6.0, price=6.0, bid=5.999, ask=6.0)
    block, failures = analyzer.size_stock(quote, side="long", horizon="swing", atr=3.0, equity=100_000.0,
                                          cash=100_000.0, risk_pct=0.01)
    assert block["stop"] == -1.5
    assert "invalid_stop" in [f["code"] for f in failures]
    assert block["quantity"] == 0


def test_short_target_below_zero_fails_with_zero_quantity():
    quote = stock_quote(last=6.0, price=6.0, bid=6.0, ask=6.001)
    block, failures = analyzer.size_stock(quote, side="short", horizon="scalp", atr=5.0, equity=100_000.0,
                                          cash=100_000.0, risk_pct=0.01)
    assert exits.default_profile("scalp").target_atr == 1.5 and block["target"] == -1.5
    assert "invalid_target" in [f["code"] for f in failures]
    assert block["quantity"] == 0


def test_reviewer_repro_swing_entry_6_atr_3_is_not_do():
    """Swing, entry 6.0, daily ATR 3.0 -> stop -1.5. The model says do; the verdict must not be do."""
    quote = stock_quote(last=6.0, price=6.0, bid=5.999, ask=6.0)
    fakes = Fakes(quote=quote, ask=model_reply(("do", 0.9)), model_configured=True)

    async def bars(symbol, horizon, interval, *, start, end, db_path):
        return {"bars": daily_bars(start=6.0, end=6.0, high_pad=2.0), "interval_minutes": 390}
    fakes.bars = bars
    result = run(stock_request(horizon="swing"), fakes)["results"][0]
    assert result["facts"]["trend"]["atr"] == 3.0
    assert "invalid_stop" in codes(result)
    assert result["verdict"] == "avoid" and result["risk"]["quantity"] == 0
    assert result["ai"]["overridden_by_gate"] is True


def test_do_is_never_returned_with_zero_quantity():
    item = {"target": {"kind": "stock", "symbol": "AAPL", "side": "long"}, "gate": {"passed": True, "failures": []},
            "facts": {"price": {}, "levels": {}, "trend": {}, "backtest": {"status": "passed"}, "news": {},
                      "option": None},
            "state": "ok", "det_flaws": [], "risk": analyzer._risk_block(quantity=0)}
    model_item = {"verdict": "do", "confidence": 0.9, "headline": "Go", "flaws": [], "would_change_if": [],
                  "reasoning_summary": "Fine."}
    result = analyzer._finish(item, model_item, None, "gpt-test")
    assert result["verdict"] != "do" and result["ai"]["overridden_by_gate"] is True
    deterministic = analyzer._finish(item, None, "no_api_key", None)
    assert deterministic["verdict"] != "do"


# --------------------------------------------------------------------------- HIGH 5: delayed chain propagation

@pytest.mark.parametrize("variant", ["chain_delayed", "data_source_delayed", "delay_minutes", "sandbox_row",
                                     "sandbox_chain"])
def test_delayed_option_data_forces_wait_and_reports_delayed(variant):
    row, extra = option_row(delayed=False, delay=0), {}
    if variant == "chain_delayed":
        extra = {"delayed": True}
    elif variant == "data_source_delayed":
        extra = {"data_source": {"delayed": True}}
    elif variant == "delay_minutes":
        row = option_row(delayed=False, delay=None, delay_minutes=15)
    elif variant == "sandbox_row":
        row = option_row(delayed=False, delay=0, source="Webull sandbox")
    else:
        extra = {"source": "Webull sandbox"}
    fakes = Fakes(chain=chain(contracts=[row], **extra), ask=model_reply(("do", 0.9)), model_configured=True)
    body = run(option_request(), fakes)
    result = body["results"][0]
    assert result["facts"]["option"]["delayed"] is True
    assert {"delayed_data", "delayed_quote"} & set(codes(result))
    assert result["verdict"] == "wait" and result["ai"]["error"] == "skipped_missing_data"
    assert fakes.calls["ask"] == 0          # a forced verdict is not worth a paid call
    assert body["data_status"]["delayed"] is True


def test_delayed_stock_quote_by_delay_minutes_forces_wait():
    fakes = Fakes(quote=stock_quote(delay_minutes=15), ask=model_reply(("do", 0.9)), model_configured=True)
    body = run(stock_request(), fakes)
    assert body["results"][0]["verdict"] == "wait" and body["data_status"]["delayed"] is True


# --------------------------------------------------------------------------- MEDIUM 8: stale follows the gates

def test_stock_quote_past_the_5s_gate_is_stale():
    old = NOW_MS - 10_000            # 10 s: past the 5 s stock gate, inside the old 60 s DATA_STALE_MS
    fakes = Fakes(quote=stock_quote(quote_time_ms=old, time=old, recv_ts_ms=old + 100),
                  ask=model_reply(("avoid", 0.9)), model_configured=True)
    body = run(stock_request(), fakes)
    assert "stale_quote" in codes(body["results"][0])
    assert body["stale"] is True and body["results"][0]["verdict"] == "wait"
    assert any("forced to wait" in note for note in body["notes"])


def test_option_without_a_quote_time_is_stale():
    row = option_row(quote_time_ms=None, time=None, recv_ts_ms=None)
    fakes = Fakes(chain=chain(contracts=[row]), ask=model_reply(("avoid", 0.9)), model_configured=True)
    body = run(option_request(), fakes)
    assert body["results"][0]["facts"]["option"]["quote_age_ms"] is None
    assert body["stale"] is True and body["results"][0]["verdict"] == "wait"


def test_data_state_follows_failure_codes():
    facts = {"price": {"available": True, "quote_age_ms": 100}, "option": None}
    assert analyzer.data_state(facts, "ok", []) == ("ok", None)
    assert analyzer.data_state(facts, "ok", [{"code": "stale_quote"}])[0] == "stale"
    assert analyzer.data_state(facts, "ok", [{"code": "delayed_quote"}])[0] == "delayed"
    with_option = {**facts, "option": {"quote_age_ms": None, "delayed": False}}
    assert analyzer.data_state(with_option, "ok", [])[0] == "stale"


# --------------------------------------------------------------------------- MEDIUM 9: local-origin guard

def _request(headers):
    from starlette.requests import Request
    return Request({"type": "http", "method": "POST", "path": "/api/analyze", "query_string": b"",
                    "server": ("127.0.0.1", 8001), "client": ("127.0.0.1", 50000),
                    "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()]})


def _allowed(headers) -> bool:
    from fastapi import HTTPException
    from backend.main import require_local_dashboard
    try:
        require_local_dashboard(_request(headers))
    except HTTPException as error:
        assert error.status_code == 403
        return False
    return True


@pytest.mark.parametrize("headers", [
    {"host": "127.0.0.1:8001", "origin": "http://evil.com@localhost"},
    {"host": "127.0.0.1:8001", "origin": "http://user:pw@localhost:5175"},
    {"host": "127.0.0.1:8001", "origin": "http://localhost/evil"},
    {"host": "127.0.0.1:8001", "origin": "http://localhost:5175?x=1"},
    {"host": "127.0.0.1:8001", "origin": "http://localhost:5175#frag"},
    {"host": "127.0.0.1:8001", "origin": "null"},
    {"host": "127.0.0.1:8001", "origin": "https://evil.example"},
    {"host": "127.0.0.1:8001", "origin": "http://localhost:99999"},
    {"host": "evil.example", "origin": "http://localhost:5175"},
    {"host": "rebind.evil.example:8001", "sec-fetch-site": "same-origin"},
    {"host": "127.0.0.1:8001", "referer": "https://evil.example/page"},
    {"host": "evil.example:8001", "referer": "http://evil.example:8001/"},
    {"host": "127.0.0.1:8001", "referer": "http://evil.com@localhost:5175/x"},
    {"host": "localhost@evil.example", "origin": "http://localhost:5175"},
    # A link on another page that hides its Referer: only Sec-Fetch-Site tells (Prompt 87 G, L4).
    {"host": "127.0.0.1:8001", "sec-fetch-site": "cross-site", "sec-fetch-mode": "navigate"},
    {"host": "127.0.0.1:8001", "sec-fetch-site": "same-site", "sec-fetch-mode": "navigate"},
])
def test_guard_rejects_foreign_or_malformed_requests(headers):
    assert _allowed(headers) is False


@pytest.mark.parametrize("headers", [
    {"host": "127.0.0.1:8001", "origin": "http://localhost:5175"},             # Vite proxy, changeOrigin
    {"host": "localhost:5175", "origin": "http://localhost:5175"},             # proxy keeping the original Host
    {"host": "127.0.0.1:5175", "origin": "http://127.0.0.1:5175", "sec-fetch-site": "same-origin"},
    {"host": "[::1]:8001", "origin": "http://[::1]:8001"},
    {"host": "localhost:5175", "referer": "http://localhost:5175/analyzer?x=1", "sec-fetch-site": "same-origin"},
    {"host": "127.0.0.1:8001", "origin": "http://localhost:5175", "sec-fetch-site": "cross-site"},     # the page, other loopback name
    {"host": "127.0.0.1:5175", "sec-fetch-site": "none", "sec-fetch-mode": "navigate"},                # typed or bookmarked
    {"host": "127.0.0.1:8001"},                                                # curl / scripts
    {"host": "testserver"},                                                    # non-browser test client
    {},
])
def test_guard_accepts_local_dashboard_and_non_browser_clients(headers):
    assert _allowed(headers) is True


@pytest.fixture
def http(monkeypatch, temp_db):
    from fastapi.testclient import TestClient
    from backend import main
    monkeypatch.setattr(main.app.state, "feed", type("Feed", (), {"db_path": temp_db})(),
                        raising=False)
    return TestClient(main.app, base_url="http://127.0.0.1:8001")


BODY = {"targets": [{"kind": "stock", "symbol": "AAPL"}], "horizon": "scalp"}


def test_http_guard_on_analyze(http):
    analyzer_routes.set_sources(Fakes().sources())
    assert http.post("/api/analyze", json=BODY, headers={"Origin": "http://localhost:5175"}).status_code == 200
    assert http.post("/api/analyze", json=BODY, headers={"Origin": "http://evil.com@localhost"}).status_code == 403
    assert http.post("/api/analyze", json=BODY, headers={"Referer": "https://evil.example/"}).status_code == 403
    assert http.post("/api/analyze", json=BODY,
                     headers={"Host": "evil.example", "Sec-Fetch-Site": "same-origin"}).status_code == 403


# --------------------------------------------------------------------------- MEDIUM 11: calendar, account, concurrency

def test_calendar_is_read_once_per_request_off_the_event_loop():
    calls = []

    def calendar():
        calls.append(threading.current_thread() is threading.main_thread())
        return []
    fakes = Fakes()
    sources = fakes.sources()
    sources.calendar = calendar
    request = option_request(targets=[
        {"kind": "option", "underlying": "AAPL", "expiry": EXPIRY, "strike": 51.0, "right": "call"},
        {"kind": "stock", "symbol": "AAPL", "side": "long"},
        {"kind": "stock", "symbol": "MSFT", "side": "long"}])
    asyncio.run(analyzer.analyze(request, db_path="x", sources=sources, use_cache=False))
    assert calls == [False]


def test_default_account_reads_only_the_target_portfolio(temp_db, monkeypatch):
    from backend import workspace
    expected = next(p for p in workspace.workspace(temp_db)["portfolios"] if p["id"] == "live")

    def no_full_scan(*_args, **_kwargs):
        raise AssertionError("workspace() values every portfolio")
    monkeypatch.setattr(workspace, "workspace", no_full_scan)
    account = analyzer._default_account(temp_db, "live")
    assert account["id"] == "live" and account["equity"] == float(expected["value"])
    assert account["cash"] == float(expected["cash"]) and account["risk_level"] == expected["risk_level"]
    assert analyzer._default_account(temp_db, "00000000-0000-0000-0000-000000000000") is None
    assert analyzer._default_account(temp_db.parent / "missing.sqlite3", "live") is None


def test_global_concurrency_limit_rejects_excess_analyses(monkeypatch):
    monkeypatch.setattr(analyzer, "MAX_CONCURRENT_ANALYSES", 1)

    async def scenario():
        slow = Fakes(bars_delay=0.3)
        first = asyncio.ensure_future(analyzer.analyze(stock_request(), db_path="x", sources=slow.sources(),
                                                       use_cache=False))
        await asyncio.sleep(0.05)
        with pytest.raises(analyzer.AnalyzerBusy):
            await analyzer.analyze(stock_request(), db_path="x", sources=Fakes().sources(), use_cache=False)
        await first
        # The slot is released afterwards (also after errors).
        return await analyzer.analyze(stock_request(), db_path="x", sources=Fakes().sources(), use_cache=False)

    assert asyncio.run(scenario())["results"]
    assert analyzer._slots == 0


def test_http_busy_is_429_with_retry_after(http, monkeypatch):
    analyzer_routes.set_sources(Fakes().sources())
    monkeypatch.setattr(analyzer, "MAX_CONCURRENT_ANALYSES", 0)
    response = http.post("/api/analyze", json=BODY)
    assert response.status_code == 429 and response.headers["retry-after"] == str(analyzer.BUSY_RETRY_SECONDS)


# --------------------------------------------------------------------------- MEDIUM 12: flaw gaps

STOCK = {"kind": "stock", "symbol": "AAPL", "side": "long"}
SHORT = {"kind": "stock", "symbol": "AAPL", "side": "short"}
CALL = {"kind": "option", "underlying": "AAPL", "expiry": EXPIRY, "strike": 51.0, "right": "call"}
PUT = {"kind": "option", "underlying": "AAPL", "expiry": EXPIRY, "strike": 49.0, "right": "put"}


def _flaws(target, *, reasons=(), hold_days=None, horizon="intraday", account=None, option=None, ext=0.1):
    facts = {"price": {"last": 50.0}, "levels": {}, "trend": {"extension_atr": ext, "higher_timeframe": "mixed"},
             "news": {}, "option": option}
    request = {"reasons": list(reasons), "hold_days": hold_days, "horizon": horizon}
    return analyzer.deterministic_flaws(target, request, facts, account if account is not None else {"positions": []},
                                        now=NOW, calendar=())


def test_zero_dte_under_swing_without_hold_days_is_flagged_high():
    option = {"dte": 0, "moneyness": "atm", "distance_pct": 0.1, "strike": 50.0, "underlying_price": 50.0,
              "expected_move": 1.0}
    flaws = _flaws(CALL, horizon="swing", option=option)
    assert [f["severity"] for f in flaws] == ["high"] and "0DTE" in flaws[0]["text"]
    assert _flaws(CALL, horizon="intraday", option=option) == []
    assert _flaws(CALL, horizon="swing", option={**option, "dte": 3}) == []


def test_hedge_must_oppose_held_exposure():
    long_stock = {"positions": [{"symbol": "AAPL", "shares": 100, "instrument": "EQUITY"}]}
    short_stock = {"positions": [{"symbol": "AAPL", "shares": -100, "instrument": "EQUITY"}]}
    long_put = {"positions": [{"symbol": "AAPL261224P00049000", "shares": 2, "instrument": "OPTION"}]}
    adds = _flaws(CALL, reasons=["hedge"], account=long_stock)
    assert len(adds) == 1 and "adds to it" in adds[0]["text"]
    assert _flaws(PUT, reasons=["hedge"], account=long_stock) == []
    assert _flaws(CALL, reasons=["hedge"], account=short_stock) == []
    assert "adds to it" in _flaws(SHORT, reasons=["hedge"], account=long_put)[0]["text"]
    assert _flaws(STOCK, reasons=["hedge"], account=long_put) == []
    mixed = {"positions": long_stock["positions"] + long_put["positions"]}
    assert "mixed" in _flaws(PUT, reasons=["hedge"], account=mixed)[0]["text"]
    unknown = {"positions": [{"symbol": "AAPL_WEIRD", "shares": 1, "instrument": "OPTION"}]}
    assert "unknown" in _flaws(PUT, reasons=["hedge"], account=unknown)[0]["text"]


def test_hedge_with_unknown_exposure_is_a_flaw():
    request = {"reasons": ["hedge"], "hold_days": None, "horizon": "intraday"}
    facts = {"price": {"last": 50.0}, "levels": {}, "trend": {}, "news": {}, "option": None}
    flaws = analyzer.deterministic_flaws(PUT, request, facts, None, now=NOW)
    assert "no portfolio position information" in flaws[0]["text"]


def test_mean_reversion_does_not_exempt_chasing():
    assert "Mean reversion reason" in _flaws(STOCK, reasons=["mean_reversion"], ext=2.6)[0]["text"]
    assert "Mean reversion reason" in _flaws(PUT, reasons=["mean_reversion"], ext=-2.6)[0]["text"]
    assert _flaws(STOCK, reasons=["mean_reversion"], ext=-2.6) == []      # buying below the mean: reverting
    assert _flaws(PUT, reasons=["mean_reversion"], ext=2.6) == []


# --------------------------------------------------------------------------- MEDIUM 13: size_option row keys

def test_lowercase_call_kind_gets_a_call_break_even():
    fakes = Fakes(chain=chain(contracts=[option_row(kind="call")]))
    result = run(option_request(), fakes)["results"][0]
    assert result["risk"]["break_even"] == pytest.approx(51.0 + 1.05)


def test_row_without_expiry_strike_or_kind_does_not_raise():
    row = option_row()
    for key in ("expiry", "strike", "kind"):
        row.pop(key)
    result = run(option_request(), Fakes(chain=chain(contracts=[row])))["results"][0]
    assert result["risk"]["break_even"] == pytest.approx(52.05)
    assert result["risk"]["exit_profile"]["kind"] == "option_premium"


def test_http_row_without_keys_is_not_500(http):
    row = option_row()
    for key in ("expiry", "strike", "kind"):
        row.pop(key)
    analyzer_routes.set_sources(Fakes(chain=chain(contracts=[row])).sources())
    expiry = (datetime.now(EASTERN).date() + timedelta(days=8)).isoformat()
    response = http.post("/api/analyze", json={"targets": [{"kind": "option", "underlying": "AAPL", "expiry": expiry,
                                                            "strike": 51.0, "right": "call"}], "horizon": "intraday"})
    assert response.status_code == 200, response.text


# --------------------------------------------------------------------------- LOW 15: strike bounds and rounding

def test_option_code_rounds_and_caps_strikes():
    assert analyzer.option_code("AAPL", EXPIRY, 249.9999999999, "call") == "AAPL261224C00250000"
    assert analyzer.option_code("AAPL", EXPIRY, 99_999.999, "put") == "AAPL261224P99999999"
    for bad in (100_000, 0, -1, float("nan")):
        with pytest.raises(ValueError):
            analyzer.option_code("AAPL", EXPIRY, bad, "call")


def test_http_strike_cap_and_rounding(http):
    analyzer_routes.set_sources(Fakes().sources())
    expiry = (datetime.now(EASTERN).date() + timedelta(days=8)).isoformat()

    def post(strike):
        return http.post("/api/analyze", json={"targets": [{"kind": "option", "underlying": "AAPL", "expiry": expiry,
                                                            "strike": strike, "right": "call"}], "horizon": "swing"})
    assert post(100_000).status_code == 422
    response = post(249.9999999999)
    assert response.status_code == 200, response.text
    assert response.json()["results"][0]["target"]["strike"] == 250.0


# --------------------------------------------------------------------------- LOW 17: data_status names the option source

def test_data_status_reports_a_differing_option_source():
    row = option_row(source="Webull sandbox")
    body = run(option_request(), Fakes(chain=chain(contracts=[row], source="Webull sandbox")))
    assert body["data_status"]["source"] == "webull"
    assert any("Webull sandbox" in note for note in body["data_status"]["notes"])


def test_data_status_keeps_schwab_when_both_agree():
    body = run(option_request(), Fakes(chain=chain(source="Schwab")))
    assert body["data_status"]["source"] == "schwab"
    assert not any("Option quotes came from" in note for note in body["data_status"]["notes"])
