"""Acceptance tests for Trade Analyzer Milestone 1:
- Stock only vs My portfolio mode isolation (zero account reads, no portfolio context in model/cache/output)
- History recovery (cache hit, cache miss -> Schwab recovery, stale bars -> recovery + no bogus chase flaw,
  deduplicated concurrent recovery, rate limit, unsupported symbol, timeout, unauthorized Schwab)
- Verdict categories & separation of market assessment, portfolio suitability, and data availability
- Closed markets, delayed quotes, unavailable providers, auth isolation, and avoiding repeated model charges.

Offline only: temp SQLite DBs and mocked data/model providers.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from backend import analyzer, analyzer_routes, auth, history, schwab
from backend.tests.test_analyzer import (
    EXPIRY, NOW, NOW_MS, Fakes, daily_bars, intraday_bars, model_reply,
    option_request, option_row, run, stock_quote, stock_request,
)
from backend.timeframes import EASTERN


@pytest.fixture(autouse=True)
def _clean_analyzer_state():
    analyzer.clear_cache()
    yield
    analyzer.clear_cache()
    analyzer_routes.set_sources(None)


def _stock_only_req(**over):
    return stock_request(mode="stock_only", portfolio_id=None, **over)


# --------------------------------------------------------------------------- 1. Stock only isolation


def test_stock_only_skips_account_reads_and_excludes_portfolio_from_model_and_output():
    small_account = {
        "id": "live", "equity": 100.0, "cash": 5.0, "option_power": 5.0,
        "risk_level": "conservative", "positions": [{"symbol": "AAPL", "shares": 50, "instrument": "EQUITY"}],
    }
    huge_account = {
        "id": "other-book", "equity": 5_000_000.0, "cash": 5_000_000.0, "option_power": 5_000_000.0,
        "risk_level": "aggressive", "positions": [],
    }
    fakes_a = Fakes(account=small_account, ask=model_reply(("do", 0.82)), model_configured=True)
    fakes_b = Fakes(account=huge_account, ask=model_reply(("do", 0.82)), model_configured=True)
    fakes_none = Fakes(account=None, ask=model_reply(("do", 0.82)), model_configured=True)

    res_a = run(_stock_only_req(reasons=["hedge"]), fakes_a)
    res_b = run(_stock_only_req(reasons=["hedge"]), fakes_b)
    res_none = run(_stock_only_req(reasons=["hedge"]), fakes_none)

    # Identical output regardless of equity, cash, holdings, or missing account.
    assert res_a == res_b == res_none
    assert fakes_a.calls["account"] == 0
    assert fakes_b.calls["account"] == 0
    assert fakes_none.calls["account"] == 0

    item = res_a["results"][0]
    assert res_a["mode"] == "stock_only"
    assert item["mode"] == "stock_only"
    assert item["verdict"] == "do"
    assert item["gate"]["passed"] is True
    assert item["risk"] is None
    assert item["plan"]["entry"] == pytest.approx(50.02)
    assert item["plan"]["stop"] == pytest.approx(48.02)
    assert item["plan"]["target"] == pytest.approx(53.02)
    assert item["assessment"]["portfolio"] is None
    assert item["assessment"]["category"] == "actionable"
    assert item["assessment"]["market"]["verdict"] == "do"

    # No account warnings (e.g., hedge exposure or missing portfolio).
    flaw_texts = " ".join(f["text"].lower() for f in item["flaws"])
    assert "portfolio" not in flaw_texts and "holds no" not in flaw_texts and "equity" not in flaw_texts

    # Model payload contains zero account/portfolio/sizing fields.
    payload = fakes_a.payloads[0]
    assert payload["stock_only"] is True
    target_payload = payload["targets"][0]
    assert "risk" not in target_payload
    assert "plan" in target_payload
    flat = json.dumps(payload).lower()
    for forbidden in ("equity", "risk_pct", "quantity", "max_loss", "portfolio", "other-book", "conservative"):
        assert forbidden not in flat


def test_stock_only_options_keep_liquidity_gates_and_avoid_fictional_equity(monkeypatch):
    from backend import option_strategy

    def forbid_size_and_plan(*args, **kwargs):
        raise AssertionError("stock_only option analysis must not call size_and_plan with fictional equity")

    monkeypatch.setattr(option_strategy, "size_and_plan", forbid_size_and_plan)

    fakes = Fakes(ask=model_reply(("do", 0.85)), model_configured=True)
    ok_res = run(option_request(mode="stock_only"), fakes)["results"][0]
    assert fakes.calls["account"] == 0
    assert ok_res["verdict"] == "do"
    assert ok_res["risk"] is None
    assert ok_res["plan"]["entry"] == pytest.approx(1.05)
    assert ok_res["plan"]["stop"] == pytest.approx(0.6825)
    assert ok_res["plan"]["target"] == pytest.approx(1.575)
    assert ok_res["plan"]["break_even"] == pytest.approx(52.05)

    # Wide option spread STILL blocks DO in stock_only mode.
    wide_fakes = Fakes(
        chain={"spot": 50.01, "spot_time": NOW_MS - 500, "contracts": [option_row(bid=0.50, ask=1.50)]},
        ask=model_reply(("do", 0.9)), model_configured=True,
    )
    blocked = run(option_request(mode="stock_only"), wide_fakes)["results"][0]
    assert blocked["verdict"] == "avoid"
    assert blocked["ai"]["overridden_by_gate"] is True
    assert blocked["assessment"]["category"] == "setup_avoid"


def test_cache_isolates_stock_only_from_portfolio_and_ignores_account_changes():
    fakes = Fakes(ask=model_reply(("do", 0.75)), model_configured=True)

    # 1. Run in portfolio mode -> cached under portfolio key.
    p1 = run(stock_request(mode="portfolio"), fakes, use_cache=True)
    assert p1["cached"] is False
    assert fakes.calls["ask"] == 1

    # 2. Switch to stock_only -> MUST miss portfolio cache and never read account.
    acct_before = fakes.calls["account"]
    s1 = run(_stock_only_req(), fakes, use_cache=True)
    assert s1["cached"] is False
    assert s1["mode"] == "stock_only"
    assert fakes.calls["ask"] == 2
    assert fakes.calls["account"] == acct_before

    # 3. Change portfolio equity & holdings -> stock_only STILL hits its own cache!
    fakes.account_data = {**fakes.account_data, "equity": 500.0, "cash": 10.0}
    s2 = run(_stock_only_req(), fakes, use_cache=True)
    assert s2["cached"] is True
    assert s2["results"] == s1["results"]
    assert fakes.calls["ask"] == 2
    assert fakes.calls["account"] == acct_before

    # 4. Portfolio mode after equity change -> MUST miss portfolio cache!
    p2 = run(stock_request(mode="portfolio"), fakes, use_cache=True)
    assert p2["cached"] is False
    assert fakes.calls["ask"] == 3
    assert p2["results"][0]["verdict"] == "wait"
    assert p2["results"][0]["assessment"]["category"] == "portfolio_constraint"

    # 5. refresh_history=True bypasses the verdict cache.
    s3 = run(_stock_only_req(refresh_history=True), fakes, use_cache=True)
    assert s3["cached"] is False
    assert fakes.calls["ask"] == 4


# --------------------------------------------------------------------------- 2. Portfolio constraint vs market verdict


def test_small_portfolio_separates_market_do_from_portfolio_constraint_wait():
    tiny_cash = {
        "id": "roth", "equity": 5600.0, "cash": 15.0, "option_power": 15.0,
        "risk_level": "balanced", "positions": [],
    }
    fakes = Fakes(account=tiny_cash, ask=model_reply(("do", 0.85)), model_configured=True)
    body = run(stock_request(horizon="swing", portfolio_id="roth"), fakes)
    r = body["results"][0]
    assert r["verdict"] == "wait"  # never misleading AVOID when market setup passed
    assert r["gate"]["passed"] is False
    assert [f["code"] for f in r["gate"]["failures"]] == ["size_zero"]
    a = r["assessment"]
    assert a["category"] == "portfolio_constraint"
    assert a["market"]["gate_passed"] is True
    assert a["market"]["verdict"] == "do"
    assert a["portfolio"]["status"] == "constrained"
    assert a["next_action"]["kind"] == "switch_stock_only"
    assert a["next_action"]["retry_helps"] is False


# --------------------------------------------------------------------------- 3. Closed market, delayed quotes, stale bars


def test_closed_market_distinguished_from_setup_wait_and_preserves_swing_behavior():
    saturday = datetime(2026, 12, 19, 17, 0, tzinfo=UTC)  # Saturday 12:00 ET
    friday_close_ms = int(datetime(2026, 12, 18, 21, 0, tzinfo=UTC).timestamp() * 1000)
    old_quote = stock_quote(quote_time_ms=friday_close_ms, time=friday_close_ms, recv_ts_ms=friday_close_ms + 200)

    # Intraday / scalp on Saturday -> market_closed WAIT (retry will not help).
    fakes_scalp = Fakes(quote=old_quote, now=saturday, ask=model_reply(("do", 0.8)), model_configured=True)
    scalp_body = run(_stock_only_req(horizon="scalp"), fakes_scalp)
    scalp_r = scalp_body["results"][0]
    assert scalp_r["verdict"] == "wait"
    assert scalp_r["assessment"]["category"] == "market_closed"
    assert scalp_r["assessment"]["data"]["market_session"] == "closed"
    assert scalp_r["assessment"]["next_action"]["retry_helps"] is False
    assert scalp_r["facts"]["price"]["available"] is True  # partial price info stays visible

    # Swing on Saturday -> relaxed freshness passes market gate and allows DO (daily bars run to Friday).
    class SaturdayFakes(Fakes):
        async def bars(self, symbol, horizon, interval, *, start, end, db_path):
            return {"bars": daily_bars(last_day=date(2026, 12, 18)), "interval_minutes": 390}
    fakes_swing = SaturdayFakes(quote=old_quote, now=saturday, ask=model_reply(("do", 0.8)), model_configured=True)
    swing_r = run(_stock_only_req(horizon="swing"), fakes_swing)["results"][0]
    assert swing_r["gate"]["passed"] is True
    assert swing_r["verdict"] == "do"
    assert swing_r["assessment"]["category"] == "actionable"


def test_stale_cached_bars_do_not_fabricate_bogus_chasing_flaw():
    """Reproduces the real-DB defect: 4-day-old intraday bars ($697) paired with a live $730 quote must NOT
    compute a bogus +66 ATR extension and flag 'chases an extended move'."""
    now = datetime(2026, 12, 21, 18, 30, tzinfo=UTC)  # Monday 13:30 ET
    now_ms = int(now.timestamp() * 1000)
    stale_1m = intraday_bars(1, price=697.0, days=(date(2026, 12, 15), date(2026, 12, 16)), until=now)
    stale_1d = daily_bars(count=60, last_day=date(2026, 12, 16), start=650.0, end=697.0)
    live_q = stock_quote(id="SPY", price=730.76, last=730.76, bid=730.75, ask=730.77,
                         quote_time_ms=now_ms - 500, time=now_ms - 500, recv_ts_ms=now_ms - 400)

    class StaleBarFakes(Fakes):
        async def bars(self, symbol, horizon, interval, *, start, end, db_path):
            self.calls["bars"] += 1
            return {"bars": stale_1d if interval == "1d" else stale_1m,
                    "interval_minutes": 390 if interval == "1d" else 1}

    fakes = StaleBarFakes(quotes={"SPY": live_q}, now=now)
    res = run(_stock_only_req(targets=[{"kind": "stock", "symbol": "SPY", "side": "long"}], horizon="scalp"), fakes)
    r = res["results"][0]
    assert r["facts"]["trend"]["bars_stale"] is True
    assert r["facts"]["trend"]["extension_atr"] is None
    assert not any("chases an extended move" in f["text"] for f in r["flaws"])
    assert r["assessment"]["data"]["history_status"] == "stale"


# --------------------------------------------------------------------------- 4. History recovery via _default_bars


def _schwab_candles_for(bars):
    out = []
    for b in bars:
        ts = int(datetime.fromisoformat(b["timestamp"].replace("Z", "+00:00")).timestamp() * 1000)
        out.append({"datetime": ts, "open": b["open"], "high": b["high"], "low": b["low"],
                    "close": b["close"], "volume": b["volume"]})
    return out


def test_default_bars_recovers_missing_history_and_deduplicates_concurrent_requests(temp_db, monkeypatch):
    """Empty cache -> authorized Schwab recovery fetches once (coalesced across concurrent callers), stores in SQLite,
    and subsequent request hits cache without calling Schwab again."""
    fetch_calls = []

    class FakeSchwabClient:
        def state(self):
            return "ok"

        async def price_history(self, symbol, *, frequency_type="minute", frequency=1, **kwargs):
            fetch_calls.append((symbol, frequency_type, frequency))
            await asyncio.sleep(0.05)
            if frequency_type == "daily":
                return _schwab_candles_for(daily_bars(count=60, last_day=date(2026, 12, 15)))
            return _schwab_candles_for(intraday_bars(frequency, days=(date(2026, 12, 15), date(2026, 12, 16))))

    fake_client = FakeSchwabClient()
    monkeypatch.setattr(schwab, "get_client", lambda: fake_client)
    monkeypatch.setattr(analyzer, "_default_schwab_state", lambda: "ok")
    monkeypatch.setattr(history, "now_ms", lambda: NOW_MS)

    async def scenario():
        start = NOW - timedelta(days=5)
        # Two concurrent requests arriving 15 seconds apart within the same minute coalesce into 1 Schwab fetch.
        r1, r2 = await asyncio.gather(
            analyzer._default_bars("AMZN", "scalp", "1m", start=start, end=NOW, db_path=temp_db, now=NOW),
            analyzer._default_bars("AMZN", "scalp", "1m", start=start, end=NOW + timedelta(seconds=15),
                                   db_path=temp_db, now=NOW),
        )
        # Third sequential call hits the newly populated SQLite cache (0 extra Schwab calls).
        r3 = await analyzer._default_bars("AMZN", "scalp", "1m", start=start, end=NOW, db_path=temp_db, now=NOW)
        return r1, r2, r3

    r1, r2, r3 = asyncio.run(scenario())
    assert len(fetch_calls) == 1
    assert len(r1["bars"]) >= 30 and len(r2["bars"]) == len(r1["bars"])
    assert r1["history_meta"]["status"] == "recovered" and r1["history_meta"]["recovered"] is True
    assert r3["history_meta"]["status"] == "cached" and r3["history_meta"]["recovered"] is False


@pytest.mark.parametrize("exc_status, expected_hist_status, expected_category, expected_retry", [
    (429, "rate_limited", "provider_error", True),
    (404, "unsupported_symbol", "unsupported_symbol", False),
    (503, "provider_error", "provider_error", True),
    (401, "unauthorized", "provider_auth", False),
])
def test_default_bars_classifies_provider_failures_and_retryability(
    temp_db, monkeypatch, exc_status, expected_hist_status, expected_category, expected_retry,
):
    class FailingSchwab:
        def state(self):
            return "ok"

        async def price_history(self, symbol, **kwargs):
            raise schwab.SchwabError(f"HTTP {exc_status}", exc_status)

    monkeypatch.setattr(schwab, "get_client", lambda: FailingSchwab())
    monkeypatch.setattr(analyzer, "_default_schwab_state", lambda: "ok")
    monkeypatch.setattr(history, "now_ms", lambda: NOW_MS)

    fakes = Fakes(quotes={"ZZZZ": stock_quote(id="ZZZZ")})
    sources = fakes.sources()
    sources.bars = analyzer._default_bars
    sources.schwab_state = lambda: "ok"

    body = asyncio.run(analyzer.analyze(
        _stock_only_req(targets=[{"kind": "stock", "symbol": "ZZZZ", "side": "long"}], horizon="scalp"),
        db_path=temp_db, sources=sources, use_cache=False,
    ))
    r = body["results"][0]
    assert r["verdict"] == "wait"
    assert r["assessment"]["data"]["history_status"] == expected_hist_status
    assert r["assessment"]["category"] == expected_category
    assert r["assessment"]["next_action"]["retry_helps"] is expected_retry


def test_retry_skips_model_charge_when_required_data_remains_unrecovered():
    class MissingBarsFakes(Fakes):
        async def bars(self, symbol, horizon, interval, *, start, end, db_path):
            self.calls["bars"] += 1
            return {
                "bars": [], "interval_minutes": 1 if interval == "1m" else 390,
                "history_meta": {
                    "status": "rate_limited", "source": None, "recovered": False,
                    "stale": False, "stale_reason": None, "retryable": True,
                    "http_status": 429, "detail": "Schwab rate limit reached.",
                },
            }

    fakes = MissingBarsFakes(ask=model_reply(("do", 0.9)), model_configured=True)
    retry_body = run(_stock_only_req(refresh_history=True), fakes)
    r = retry_body["results"][0]
    assert fakes.calls["ask"] == 0  # zero repeated model charge when data recovery failed
    assert r["ai"]["used"] is False and r["ai"]["error"] == "skipped_missing_data"
    assert r["verdict"] == "wait"
    assert r["assessment"]["category"] == "provider_error"
    assert r["assessment"]["next_action"]["retry_helps"] is True


# --------------------------------------------------------------------------- 5. HTTP contract & auth isolation


def test_http_stock_only_rejects_portfolio_id_and_preserves_protected_portfolio_auth(temp_db, monkeypatch):
    from fastapi.testclient import TestClient
    from backend import main

    monkeypatch.setattr(main.app.state, "feed", SimpleNamespace(db_path=temp_db), raising=False)
    account = auth.create_account(temp_db, auth.SignUp(display_name="Owner", login="owner@example.com",
                                                       password="StrongPassword!123"))
    # Find the protected profile's Default portfolio id.
    import sqlite3
    with sqlite3.connect(temp_db) as conn:
        protected_book = conn.execute(
            "SELECT id FROM paper_portfolios WHERE profile_id=?", (account["id"],)
        ).fetchone()[0]

    other = auth.create_account(temp_db, auth.SignUp(display_name="Other", login="other@example.com",
                                                     password="StrongPassword!456"))
    owner_token, _ = auth.create_session(temp_db, account["id"])
    other_token, _ = auth.create_session(temp_db, other["id"])

    fakes = Fakes(ask=model_reply(("do", 0.8)), model_configured=True)
    analyzer_routes.set_sources(fakes.sources())
    client = TestClient(main.app, base_url="http://127.0.0.1:8001")

    # Rejects portfolio_id when mode is stock_only.
    bad = client.post("/api/analyze", json={
        "targets": [{"kind": "stock", "symbol": "AAPL"}], "horizon": "swing",
        "mode": "stock_only", "portfolio_id": protected_book,
    })
    assert bad.status_code == 422

    # Protected portfolio in portfolio mode rejects signed-out (401) and wrong user (403).
    unauth = client.post("/api/analyze", json={
        "targets": [{"kind": "stock", "symbol": "AAPL"}], "horizon": "swing",
        "mode": "portfolio", "portfolio_id": protected_book,
    })
    assert unauth.status_code == 401
    client.cookies.set(auth.COOKIE_NAME, other_token)
    wrong = client.post("/api/analyze", json={
        "targets": [{"kind": "stock", "symbol": "AAPL"}], "horizon": "swing",
        "mode": "portfolio", "portfolio_id": protected_book,
    })
    assert wrong.status_code == 403

    # Owner session succeeds in portfolio mode.
    client.cookies.set(auth.COOKIE_NAME, owner_token)
    ok_port = client.post("/api/analyze", json={
        "targets": [{"kind": "stock", "symbol": "AAPL"}], "horizon": "swing",
        "mode": "portfolio", "portfolio_id": protected_book,
    })
    client.cookies.clear()
    assert ok_port.status_code == 200 and ok_port.json()["mode"] == "portfolio"

    # Stock only mode succeeds without reading any protected portfolio.
    acct_before = fakes.calls["account"]
    ok_stock = client.post("/api/analyze", json={
        "targets": [{"kind": "stock", "symbol": "AAPL"}], "horizon": "swing", "mode": "stock_only",
    })
    assert ok_stock.status_code == 200
    body = ok_stock.json()
    assert body["mode"] == "stock_only"
    assert body["results"][0]["verdict"] == "do"
    assert body["results"][0]["risk"] is None
    assert fakes.calls["account"] == acct_before


def test_to_webull_raw_preserves_after_hours_last_when_bid_or_ask_is_zero():
    from backend import live_feed, webull
    quote = {"symbol": "AAPL", "last": 250.5, "bid": 0.0, "ask": 0.0, "bid_size": 0, "ask_size": 0,
             "quote_time_ms": NOW_MS - 1000, "trade_time_ms": NOW_MS - 1000, "recv_ts_ms": NOW_MS}
    raw = live_feed.to_webull_raw(quote)
    assert "bid" not in raw and "ask" not in raw
    normalized = webull.normalize_stream_message(raw, NOW_MS)
    assert normalized["last"] == pytest.approx(250.5)
    assert normalized["bid"] is None and normalized["ask"] is None


def test_http_portfolio_authorization_fails_closed_on_database_error(temp_db, monkeypatch):
    import sqlite3
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    from backend import auth, main

    monkeypatch.setattr(main.app.state, "feed", SimpleNamespace(db_path=temp_db), raising=False)
    fakes = Fakes(ask=model_reply(("do", 0.72)), model_configured=True)
    analyzer_routes.set_sources(fakes.sources())

    def broken_guard(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(auth, "require_book_write", broken_guard)
    client = TestClient(main.app, base_url="http://127.0.0.1:8001")
    resp = client.post("/api/analyze", json={
        "targets": [{"kind": "stock", "symbol": "AAPL"}], "horizon": "swing",
        "mode": "portfolio", "portfolio_id": "live",
    })
    assert resp.status_code == 503
    assert fakes.calls["account"] == 0


def test_history_is_stale_flags_incomplete_same_day_intraday_after_close_and_half_day():
    # Regular session (2026-12-16 closes 16:00 ET = 21:00 UTC), checked at 16:10 ET (21:10 UTC).
    after_close = datetime(2026, 12, 16, 21, 10, tzinfo=UTC)
    morning_only = [{"timestamp": datetime(2026, 12, 16, 15, 0, tzinfo=UTC).isoformat()}]  # 10:00 ET 15m bar
    stale, reason = analyzer.history_is_stale(morning_only, "15m", after_close)
    assert stale is True
    assert "16:00 ET" in (reason or "")

    complete_close = [{"timestamp": datetime(2026, 12, 16, 20, 45, tzinfo=UTC).isoformat()}]  # 15:45 ET 15m bar -> ends 16:00 ET
    stale_ok, reason_ok = analyzer.history_is_stale(complete_close, "15m", after_close)
    assert stale_ok is False and reason_ok is None

    # Half day (2026-12-24 closes 13:00 ET = 18:00 UTC), checked at 13:10 ET (18:10 UTC).
    half_day_after = datetime(2026, 12, 24, 18, 10, tzinfo=UTC)
    half_day_complete = [{"timestamp": datetime(2026, 12, 24, 17, 45, tzinfo=UTC).isoformat()}]  # 12:45 ET -> ends 13:00 ET
    stale_hd_ok, _ = analyzer.history_is_stale(half_day_complete, "15m", half_day_after)
    assert stale_hd_ok is False

    half_day_short = [{"timestamp": datetime(2026, 12, 24, 15, 0, tzinfo=UTC).isoformat()}]  # 10:00 ET
    stale_hd_bad, reason_hd = analyzer.history_is_stale(half_day_short, "15m", half_day_after)
    assert stale_hd_bad is True
    assert "13:00 ET" in (reason_hd or "")
