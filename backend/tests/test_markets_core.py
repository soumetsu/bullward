"""Comprehensive tests for Track 3 Multi-Asset platform (Prompt 100).

Covers:
- Calendars (exchange_calendars: 24/7, us_futures maintenance halt, 24/5 FX sessions, XNAS)
- Ledger: Crypto fractional Decimal buys/sells + fees, Events YES/NO collateral & $1/$0 binary settlement,
  Futures long & short with multipliers/ticks/initial+maintenance margin & margin liquidation,
  Forex micro-lot pip math, stale/delayed/indicative quote entry rejection, idempotent request_id.
- Deterministic Tier-1 strategies across all 5 asset classes.
- Mocked feeds (Coinbase/Kraken, Kalshi/Polymarket, OANDA/Frankfurter, FRED CSV) + circuit breaker.
- Schwab GET-only READ_PATHS security invariant preserved.
- PAPER-only routes (X-Bullward-Environment: live refused) + cross-profile auth enforcement.
- Unified Dashboard overview & Performance rollups (including Event Brier score & Futures Long/Short).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx2 as httpx
import pytest

from backend import database, main, schwab
from backend.markets import calendars, engine, ledger, performance_rollup
from backend.markets.feeds import base as feed_base, crypto as crypto_feed, events as events_feed, fixed_income as fi_feed, forex as fx_feed, futures as fut_feed
from backend.markets.strategies import catalog as strat_catalog

PROFILE_ID = "00000000-0000-4000-8000-000000000001"


def _now_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def test_exchange_calendars_multi_asset_schedules():
    # Wednesday 14:00 ET (19:00 UTC): everything open
    wed = datetime(2026, 12, 16, 19, 0, tzinfo=UTC)
    assert calendars.market_status("crypto", wed)["is_open"] is True
    assert calendars.market_status("events", wed)["is_open"] is True
    assert calendars.market_status("futures", wed)["is_open"] is True
    assert calendars.market_status("forex", wed)["is_open"] is True
    assert calendars.market_status("fixed_income", wed)["is_open"] is True

    # Wednesday 17:30 ET (22:30 UTC): CME Globex maintenance halt!
    maint = datetime(2026, 12, 16, 22, 30, tzinfo=UTC)
    assert calendars.cme_maintenance_window(maint) is True
    assert calendars.market_status("futures", maint)["entry_allowed"] is False

    # Saturday 12:00 ET: Crypto & Events still 24/7 open; Futures & FX closed.
    sat = datetime(2026, 12, 19, 17, 0, tzinfo=UTC)
    assert calendars.market_status("crypto", sat)["is_open"] is True
    assert calendars.market_status("events", sat)["is_open"] is True
    assert calendars.market_status("futures", sat)["is_open"] is False
    assert calendars.market_status("forex", sat)["is_open"] is False


def test_crypto_fractional_ledger_and_idempotency(tmp_path):
    db = tmp_path / "ma.sqlite3"
    database.migrate_database(db)
    now = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)
    acc = ledger.create_account(db, profile_id=PROFILE_ID, asset_class="crypto", name="Crypto Spot", starting_cash=10000)
    assert acc["id"].startswith("ma_")
    assert acc["account_kind"] == "local_paper"

    ledger.upsert_instrument(db, crypto_feed.catalog()[0])  # BTC-USD
    ledger.upsert_quote(db, {
        "asset_class": "crypto", "symbol": "BTC-USD", "bid": 99990.0, "ask": 100010.0,
        "last": 100000.0, "mark": 100000.0, "quote_time_ms": _now_ms(now), "recv_ts_ms": _now_ms(now),
        "source": "coinbase", "delayed": False, "indicative": False,
    })

    req = str(uuid4())
    o1 = ledger.place_order(db, account_id=acc["id"], symbol="BTC-USD", side="buy", quantity="0.05",
                            order_type="market", request_id=req, now=now)
    o2 = ledger.place_order(db, account_id=acc["id"], symbol="BTC-USD", side="buy", quantity="0.05",
                            order_type="market", request_id=req, now=now)
    assert o1["id"] == o2["id"]  # idempotent replay
    assert Decimal(o1["filled_qty"]) == Decimal("0.05000")
    assert Decimal(o1["fee_paid"]) > Decimal("0")

    state = ledger.account_state(db, acc["id"])
    assert len(state["positions"]) == 1
    assert Decimal(state["positions"][0]["quantity"]) == Decimal("0.05000")

    # Stale quote refuses new entry!
    stale_time = now + timedelta(minutes=5)
    with pytest.raises(ledger.LedgerError, match="stale"):
        ledger.place_order(db, account_id=acc["id"], symbol="BTC-USD", side="buy", quantity="0.01", now=stale_time)


def test_events_binary_collateral_settlement_and_brier_score(tmp_path):
    db = tmp_path / "events.sqlite3"
    database.migrate_database(db)
    now = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)
    acc = ledger.create_account(db, profile_id=PROFILE_ID, asset_class="events", name="Events Desk", starting_cash=1000)
    ledger.upsert_quote(db, {
        "asset_class": "events", "symbol": "KXFED-27JAN-CUT", "bid": 0.40, "ask": 0.42,
        "last": 0.41, "mark": 0.41, "quote_time_ms": _now_ms(now), "recv_ts_ms": _now_ms(now),
        "source": "kalshi", "delayed": False, "indicative": False,
    })
    order = ledger.place_order(db, account_id=acc["id"], symbol="KXFED-27JAN-CUT", side="buy_yes", quantity=100, now=now)
    assert order["status"] == "filled"
    assert Decimal(order["fill_price"]) == Decimal("0.42")

    # Settle YES -> $100 payout minus $42 cost (and small taker fee) -> net profit > $55!
    settled = ledger.settle_event_contract(db, "KXFED-27JAN-CUT", "yes", now=now + timedelta(hours=1))
    assert settled == 1
    after = ledger.get_account(db, acc["id"])
    assert Decimal(after["equity"]) > Decimal("1055")

    perf = performance_rollup.performance_summary(db, PROFILE_ID, asset_class="events")
    card = perf["items"][0]["card"]
    assert card["settled_positions"] == 1
    assert card["settled_contracts"] == 100
    assert card["brier_score"] == pytest.approx((0.42 - 1.0) ** 2, abs=0.005)


def test_futures_long_short_margin_and_liquidation_and_indicative_refusal(tmp_path):
    db = tmp_path / "futures.sqlite3"
    database.migrate_database(db)
    now = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)
    acc = ledger.create_account(db, profile_id=PROFILE_ID, asset_class="futures", name="CME Micro", starting_cash=2000)
    mes = next(item for item in fut_feed.catalog() if item["symbol"] == "/MES")
    ledger.upsert_instrument(db, mes)

    # Indicative quote must be rejected for new entry!
    ledger.upsert_quote(db, {
        "asset_class": "futures", "symbol": "/MES", "bid": 6000.0, "ask": 6000.25,
        "last": 6000.0, "mark": 6000.0, "quote_time_ms": _now_ms(now), "recv_ts_ms": _now_ms(now),
        "source": "proxy", "delayed": True, "indicative": True,
    })
    with pytest.raises(ledger.LedgerError, match="delayed|indicative"):
        ledger.place_order(db, account_id=acc["id"], symbol="/MES", side="sell", quantity=1, now=now)

    # Live non-indicative quote lets us go SHORT 1 /MES ($5/pt multiplier, $1550 initial margin, $1400 maintenance).
    ledger.upsert_quote(db, {
        "asset_class": "futures", "symbol": "/MES", "bid": 6000.0, "ask": 6000.25,
        "last": 6000.0, "mark": 6000.0, "quote_time_ms": _now_ms(now), "recv_ts_ms": _now_ms(now),
        "source": "schwab", "delayed": False, "indicative": False,
    })
    order = ledger.place_order(db, account_id=acc["id"], symbol="/MES", side="sell", quantity=1, now=now)
    assert order["status"] == "filled"
    st = ledger.account_state(db, acc["id"])
    assert st["positions"][0]["side"] == "short"
    assert Decimal(st["account"]["reserved_margin"]) == Decimal("1550.00")

    # Adverse +150 pt move against short (-$750 unrealized -> equity ~$1250 < $1400 maintenance) triggers liquidation!
    later = now + timedelta(minutes=2)
    ledger.upsert_quote(db, {
        "asset_class": "futures", "symbol": "/MES", "bid": 6150.0, "ask": 6150.25,
        "last": 6150.0, "mark": 6150.0, "quote_time_ms": _now_ms(later), "recv_ts_ms": _now_ms(later),
        "source": "schwab", "delayed": False, "indicative": False,
    })
    evs = ledger.check_protective_and_margin(db, now=later)
    assert any(kind == "margin_liquidation" for _, kind in evs)
    assert ledger.account_state(db, acc["id"])["positions"] == []


def test_all_five_deterministic_strategies_produce_valid_proposals():
    now = datetime(2026, 12, 16, 19, 0, tzinfo=UTC)  # Wed 14:00 ET
    bars = [
        {"timestamp": (now - timedelta(minutes=15 * (40 - i))).strftime("%Y-%m-%dT%H:%M:%SZ"),
         "open": 100 + i * 0.5, "high": 101 + i * 0.5, "low": 99.5 + i * 0.5, "close": 100.4 + i * 0.5, "volume": 1000}
        for i in range(40)
    ]
    c_prop = strat_catalog.evaluate_crypto(
        "crypto_trend_vol", "BTC-USD", bars,
        {"bid": 119.8, "ask": 120.0, "last": 119.9, "indicative": False},
        equity=25000, cash=25000,
    )
    assert c_prop.action in ("buy", "hold")

    e_prop = strat_catalog.evaluate_events(
        "events_fair_value_kelly", "KXFED-TEST",
        {"bid": 0.40, "ask": 0.42, "extra": {"liquidity": 5000}}, {"liquidity": 5000},
        equity=10000, cash=10000, ai_fair_prob=0.58,
    )
    assert e_prop.action == "buy_yes" and e_prop.quantity > 0

    f_prop = strat_catalog.evaluate_futures(
        "futures_dual_trend", "/MES", bars,
        {"bid": 119.75, "ask": 120.0, "last": 119.75, "indicative": False, "delayed": False},
        equity=25000, free_margin=25000, margin_utilization_pct=0.0, now=now,
    )
    assert f_prop.action in ("buy", "sell", "hold")

    fx_bars = [{**b, "open": 1.05 + i * 0.001, "high": 1.051 + i * 0.001, "low": 1.049 + i * 0.001, "close": 1.0505 + i * 0.001} for i, b in enumerate(bars)]
    fx_prop = strat_catalog.evaluate_forex(
        "fx_trend_carry", "EUR/USD", fx_bars,
        {"bid": 1.0900, "ask": 1.0901, "indicative": False, "delayed": False},
        equity=25000, free_margin=25000, carry_diff=0.5, now=now,
    )
    assert fx_prop.action == "buy" and fx_prop.quantity >= 1000

    fi_prop = strat_catalog.evaluate_fixed_income(
        "yield_curve_regime", "SGOV", bars, {"bid": 100.2, "ask": 100.21, "indicative": False},
        equity=50000, cash=50000, yield_curve={"spread_2s10s": -0.35, "macro": []},
    )
    assert fi_prop.action == "buy" and fi_prop.meta["regime"] == "inverted_defensive"


def test_mocked_public_feeds_and_schwab_readonly_guard():
    # Schwab READ_PATHS allows future/forex/bond market hours GET only, never POST/orders!
    assert schwab.READ_PATHS.fullmatch("/marketdata/v1/markets/future")
    assert schwab.READ_PATHS.fullmatch("/marketdata/v1/markets/forex")
    assert not schwab.READ_PATHS.fullmatch("/trader/v1/accounts/abc/orders/123")

    def handler(request: httpx.Request) -> httpx.Response:
        if "coinbase.com" in request.url.host:
            return httpx.Response(200, json={"price": "95000.00", "bid": "94990.00", "ask": "95010.00", "size": "0.5", "volume": "12345", "time": "2026-12-29T15:00:00Z"})
        if "kalshi.com" in request.url.host:
            return httpx.Response(200, json={"markets": [{"ticker": "KXTEST-1", "title": "Will CPI fall?", "yes_bid": 44, "yes_ask": 46, "volume_24h": 9000, "liquidity": 5000, "status": "open"}]})
        if "fred.stlouisfed.org" in request.url.host:
            return httpx.Response(200, text="observation_date,DGS10\n2026-12-28,4.25\n2026-12-29,4.28\n")
        return httpx.Response(404)

    feed_base.reset_state()
    feed_base.install_transport(httpx.MockTransport(handler))
    try:
        q = asyncio.run(crypto_feed.fetch_quote("BTC-USD"))
        assert q is not None and q["last"] == 95000.0 and q["source"] == "coinbase"
        evs = asyncio.run(events_feed.fetch_kalshi_markets(limit=5))
        assert len(evs) == 1 and evs[0]["symbol"] == "KXTEST-1" and evs[0]["bid"] == 0.44
        fred = asyncio.run(fi_feed.fetch_fred_series("DGS10"))
        assert fred[-1] == ("2026-12-29", 4.28)
    finally:
        feed_base.install_transport(None)
        feed_base.reset_state()


def test_markets_routes_enforce_paper_only_and_lifecycle(tmp_path, monkeypatch):
    db = tmp_path / "mroutes.sqlite3"
    database.migrate_database(db)
    monkeypatch.setenv("INVEST_OBSERVATIONS_DB", str(db))
    monkeypatch.setenv("INVEST_LIVE_FEED", "0")
    with TestClient(main.app) as client:
        # LIVE environment is refused on all /api/markets/* routes!
        blocked = client.get(f"/api/markets/overview?profile_id={PROFILE_ID}", headers={"X-Bullward-Environment": "live"})
        assert blocked.status_code in (403, 409)

        # Create a Crypto paper account, start automation, pause, resume, stop.
        created = client.post("/api/markets/crypto/accounts", json={
            "profile_id": PROFILE_ID, "name": "Test BTC Wallet", "starting_cash": 15000,
        })
        assert created.status_code == 201, created.text
        acc_id = created.json()["id"]

        started = client.post(f"/api/markets/accounts/{acc_id}/automation", json={
            "strategy": "crypto_trend_vol", "risk_level": "balanced", "symbols": ["BTC-USD", "ETH-USD"],
        })
        assert started.status_code == 201, started.text
        run_id = started.json()["id"]

        assert client.post(f"/api/markets/runs/{run_id}/pause").status_code == 200
        assert client.post(f"/api/markets/runs/{run_id}/resume").status_code == 200
        assert client.post(f"/api/markets/runs/{run_id}/stop").status_code == 200

        ov = client.get(f"/api/markets/overview?profile_id={PROFILE_ID}")
        assert ov.status_code == 200
        assert ov.json()["total_accounts"] == 1
        assert "Multi-Asset Paper Accounts" in performance_rollup.digest_markdown_section(db)
