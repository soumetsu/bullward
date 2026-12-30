"""Regression tests verifying every blocker & high-severity finding from the cross-model Codex review."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import json
import sqlite3
import pytest

from backend import ai_router, database, exits, option_strategy, paper_automation as pa, risk, sim_lab, sim_lab_ai, venues
from backend.markets import engine as ma_engine, ledger as ma_ledger
from backend.markets.feeds import events as events_feed, forex as fx_feed
from backend.markets.strategies import catalog as strat_catalog

PROFILE_ID = "00000000-0000-4000-8000-000000000001"


def _make_intraday_bars(start_dt: datetime, count: int, *, base: float = 100.0, step: float = 0.2):
    out = []
    px = base
    for i in range(count):
        ts = start_dt + timedelta(minutes=15 * i)
        o = px
        c = max(1.0, px + step)
        out.append({
            "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "ts_ms": int(ts.timestamp() * 1000),
            "open": round(o, 4), "high": round(max(o, c) + 0.5, 4),
            "low": round(min(o, c) - 0.3, 4), "close": round(c, 4),
            "volume": 200_000, "ended": True,
        })
        px = c
    return out


def test_sim_lab_fill_bar_close_lookahead_canary():
    """Mutating AAA's fill-bar high/low/close MUST NOT alter BBB's filled quantity at that same bar's open."""
    t0 = datetime(2026, 12, 1, 14, 30, tzinfo=UTC)
    bars_a = _make_intraday_bars(t0, 45, base=100.0, step=0.4)
    bars_b = _make_intraday_bars(t0, 45, base=50.0, step=0.2)

    # Second copy: keep every bar's OPEN identical, wildly inflate AAA's close on bar 30..44.
    bars_a_mut = [dict(b) for b in bars_a]
    for b in bars_a_mut[28:]:
        b["high"] = b["open"] * 4.0
        b["close"] = b["open"] * 3.5

    r1 = sim_lab.simulate_window(
        {"AAA": bars_a, "BBB": bars_b, "SPY": bars_a},
        symbols=["AAA", "BBB"], engine="single_strategy", interval="15m",
        start_date=date(2026, 12, 1), end_date=date(2026, 12, 2),
        starting_equity=25_000.0, config={"strategy": "ema"},
    )
    r2 = sim_lab.simulate_window(
        {"AAA": bars_a_mut, "BBB": bars_b, "SPY": bars_a},
        symbols=["AAA", "BBB"], engine="single_strategy", interval="15m",
        start_date=date(2026, 12, 1), end_date=date(2026, 12, 2),
        starting_equity=25_000.0, config={"strategy": "ema"},
    )
    b1 = [t for t in r1["trades"] if t["symbol"] == "BBB"]
    b2 = [t for t in r2["trades"] if t["symbol"] == "BBB"]
    assert b1 and b2
    assert b1[0]["entry_time"] == b2[0]["entry_time"]
    assert b1[0]["quantity"] == b2[0]["quantity"]
    assert b1[0]["entry_price"] == b2[0]["entry_price"]


def test_sim_lab_ai_budget_reserved_before_call_and_deepseek_allowlists(monkeypatch):
    """Per-experiment budget must block before sending; all 7 new tasks shape cleanly in deepseek_payload."""
    calls = []

    async def fake_ask(*args, **kwargs):
        calls.append((args, kwargs))
        return ai_router.AIResult(None, "none", None, False, "should_not_run", 0.005)

    monkeypatch.setattr(ai_router, "ask_json", fake_ask)
    adv = sim_lab_ai.CausalAIAdvisor(symbols=["F", "SPY"], blind_dates=True, budget_usd=0.00001)
    _, src = adv.triage_session(
        as_of=datetime(2026, 12, 15, 20, 0, tzinfo=UTC),
        snapshot={"benchmark_recent_return_pct": 1.2, "open_positions": 1, "equity_vs_start_pct": 0.5},
    )
    assert src == "budget_cap"
    assert len(calls) == 0 and adv.stats.budget_skips == 1

    # Verify BlindMapper masks 1-char ticker, months, weekdays, and uses no spy_ key.
    masked = adv.mapper.mask_payload({"note": "F rallied on Monday December 15, 2026", "spy_key": 1})
    assert "2026" not in str(masked) and "December" not in str(masked) and "Monday" not in str(masked)
    assert " F " not in f" {masked['note']} "

    # Verify DeepSeek payload allowlists exist and accept all 7 new tasks without KeyError.
    samples = {
        "sim_strategy_check": {"moment": "Session 001", "market": {"benchmark_recent_return_pct": 1.0, "open_positions": 0, "equity_vs_start_pct": 0.0, "secret": "drop"}},
        "sim_trade_review": {"moment": "Session 001", "asset": "SYM_01", "sector": "equity", "playbook": "ema", "side": "long", "signal_strength": 0.8, "features": {"atr_pct": 1.5}, "session_regime": "trend_up", "session_risk_tone": "risk_on"},
        "ma_event_triage": {"symbol": "KXTEST", "venue": "kalshi", "mark": 0.45, "resolution_rules": "Official CPI"},
        "ma_macro_regime": {"spread_2s10s": -0.2, "inverted": True, "macro": [{"series": "DGS10", "value": 4.2}]},
        "ma_trade_review": {"asset_class": "crypto", "symbol": "BTC-USD", "strategy": "crypto_trend_vol", "side": "buy", "meta": {"atr": 100.0}},
        "ma_daily_review": {"asset_class": "crypto", "account": {"name": "Paper"}, "card": {"net_pnl": 50.0}},
        "ma_daily_summary": {"asset_class": "crypto", "day": {"return_pct": 1.2}, "results": {"win_rate": 60.0}},
    }
    for task, payload in samples.items():
        shaped = ai_router.deepseek_payload(task, payload)
        assert shaped
        assert "secret" not in str(shaped)


def test_vertical_spread_router_fails_closed_instead_of_single_leg_fallback(tmp_path):
    db = tmp_path / "spread.sqlite3"
    database.migrate_database(db)
    facts = {
        "symbol": "SPY", "close": 585.0, "account": {"book": "live"},
        "option_plan": {"code": "SPY270115C00580000", "short_code": "SPY270115C00595000", "structure": "bull_call_spread", "limit": "6.20"},
    }
    # Insert a routing job row so route() updates it cleanly to skipped.
    with database.closing(sqlite3.connect(str(db))) as conn:
        conn.execute(
            "INSERT INTO paper_automation_runs (id, book, symbol, interval, strategy, short_window, long_window, enabled, test_mode, started_at) VALUES ('r1','live','SPY','15m','sma',2,3,1,0,'2026-12-18T15:00:00Z')"
        )
        conn.execute(
            "INSERT INTO paper_automation_jobs (id, run_id, book, symbol, interval, strategy, candle, cutoff, status, reason) VALUES (1,'r1','live','SPY','15m','sma','2026-12-18T15:00:00Z','2026-12-18T15:15:00Z','routing','')"
        )
        conn.commit()
    option_strategy.route(db, 1, facts, "buy", 2)
    with database.closing(sqlite3.connect(str(db))) as conn:
        status, reason = conn.execute("SELECT status, reason FROM paper_automation_jobs WHERE id=1").fetchone()
    assert status == "skipped"
    assert "two-leg" in reason.lower()


def test_option_scale_out_routes_partial_qty_and_preserves_level_on_failure(tmp_path, monkeypatch):
    db = tmp_path / "opt_trim.sqlite3"
    database.migrate_database(db)
    now_buy = datetime.now(UTC)
    now_buy_ms = int(now_buy.timestamp() * 1000)
    now_rth = datetime(2026, 12, 18, 16, 0, tzinfo=UTC)  # 11:00 AM ET regular session
    now_rth_ms = int(now_rth.timestamp() * 1000)
    plan = risk.build_exit_plan(5.00, stop_pct=0.35, take_profit_pct=0.80, trail_pct=0.18, expiry="2027-01-15", now=now_rth)
    plan = risk.ExitPlan(**{**plan.__dict__, "scale_out": ((0.30, 0.40), (0.65, 0.35))})
    monkeypatch.setattr(venues.options, "listed", lambda *a, **k: [{"symbol": "SPY270115C00580000"}])
    monkeypatch.setattr(
        venues.options, "quotes",
        lambda db_p, codes: {
            "SPY270115C00580000": {
                "symbol": "SPY270115C00580000", "expiry": "2027-01-15", "kind": "CALL", "strike": 580.0,
                "bid": 4.95, "ask": 5.00, "last": 5.00, "bid_size": 25, "ask_size": 25,
                "open_interest": 2000, "volume": 1000, "time": now_buy_ms, "quote_time_ms": now_buy_ms, "recv_ts_ms": now_buy_ms,
            }
        },
    )
    with database.closing(sqlite3.connect(str(db))) as conn:
        conn.execute("UPDATE paper_accounts SET cash='50000' WHERE id='live'")
        conn.execute(
            "INSERT INTO paper_automation_runs (id, book, symbol, interval, strategy, short_window, long_window, enabled, test_mode, started_at) VALUES ('r1','live','SPY','15m','sma',2,3,1,0,'2026-12-18T15:00:00Z')"
        )
        conn.execute(
            "INSERT INTO paper_automation_jobs (id, run_id, book, symbol, interval, strategy, candle, cutoff, status, reason) VALUES (1,'r1','live','SPY','15m','sma','2026-12-18T15:00:00Z','2026-12-18T15:15:00Z','filled','')"
        )
        conn.commit()
    st_buy, _ = venues.submit(db, "live", "SPY270115C00580000", True, "BUY", 5, Decimal("5.00"), "t_buy_1")
    assert st_buy == "filled"
    with database.closing(sqlite3.connect(str(db))) as conn:
        conn.execute(
            """INSERT INTO automation_positions (
                id, run, book, symbol, code, instrument, venue, entry_job, status, quantity,
                entry_price, exit_plan, sizing, gates, created_at, opened_at, high_water, exit_attempts
            ) VALUES ('p1','r1','live','SPY','SPY270115C00580000','option','local',1,'open',5,'5.00',?,?,?,?,?,'5.00',0)""",
            (json.dumps(plan.to_dict()), json.dumps({"quantity": 5}), json.dumps({}), now_rth.isoformat(), now_rth.isoformat()),
        )
        conn.commit()

    # 1) Simulate a failed trim submission: routes ONLY 2 contracts (not 5) and leaves scaled_levels_done == 0!
    routed_calls = []
    def failing_submit(db_path, book, code, is_opt, side, qty, limit, ref, **kwargs):
        routed_calls.append((side, qty))
        raise ValueError("Simulated venue failure")

    with database.closing(sqlite3.connect(str(db))) as conn:
        conn.row_factory = sqlite3.Row
        row = dict(conn.execute("SELECT * FROM automation_positions WHERE id='p1'").fetchone())
    dec = risk.OptionTrimDecision("reduce", "scale_out", 6.60, 6.60, 3.25, reduce_quantity=2, levels_done=1)
    quote = {"SPY270115C00580000": {"symbol": "SPY270115C00580000", "expiry": "2027-01-15", "bid": 6.60, "ask": 6.70, "bid_size": 20, "ask_size": 20, "time": now_rth_ms, "quote_time_ms": now_rth_ms, "recv_ts_ms": now_rth_ms}}
    res = pa._route_exit(db, row, dec, quote, failing_submit, now_rth, quantity=2, levels=1)
    assert res == "failed"
    assert routed_calls == [("SELL", 2)]  # NEVER routed all 5 contracts!
    with database.closing(sqlite3.connect(str(db))) as conn:
        conn.row_factory = sqlite3.Row
        after = dict(conn.execute("SELECT * FROM automation_positions WHERE id='p1'").fetchone())
    assert after["quantity"] == 5
    assert json.loads(after["exit_plan"])["scaled_levels_done"] == 0
    assert "option_pending_trim" not in json.loads(after["sizing"])

    # 2) Verified partial trim fill via real venues.submit: sells ONLY 2, leaves 3 open, advances scaled_levels_done to 1!
    res2 = pa._route_exit(db, after, dec, quote, venues.submit, now_rth + timedelta(seconds=5), quantity=2, levels=1)
    assert res2 == "partial"
    with database.closing(sqlite3.connect(str(db))) as conn:
        conn.row_factory = sqlite3.Row
        trimmed = dict(conn.execute("SELECT * FROM automation_positions WHERE id='p1'").fetchone())
    assert trimmed["status"] == "open"
    assert trimmed["quantity"] == 3
    assert json.loads(trimmed["exit_plan"])["scaled_levels_done"] == 1
    assert "option_pending_trim" not in json.loads(trimmed["sizing"])


def test_fx_usd_jpy_margin_and_cross_conversion(tmp_path):
    """USD/JPY 1,000 units at 10x leverage MUST lock $100 USD margin (not $15,004!)."""
    db = tmp_path / "fx.sqlite3"
    database.migrate_database(db)
    now = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)  # Wednesday during London-NY overlap
    now_ms = int(now.timestamp() * 1000)
    acc = ma_ledger.create_account(db, profile_id=PROFILE_ID, asset_class="forex", name="FX Paper", starting_cash=1000, leverage_limit=10)
    ma_ledger.upsert_quote(db, {
        "asset_class": "forex", "symbol": "USD/JPY", "bid": 149.98, "ask": 150.02, "last": 150.0, "mark": 150.0,
        "quote_time_ms": now_ms, "recv_ts_ms": now_ms, "source": "oanda_practice", "delayed": False, "indicative": False,
    })
    order = ma_ledger.place_order(db, account_id=acc["id"], symbol="USD/JPY", side="buy", quantity=1000, now=now)
    assert order["status"] == "filled"
    st = ma_ledger.account_state(db, acc["id"])
    assert Decimal(st["account"]["reserved_margin"]) == Decimal("100.00")

    # Cross pair EUR/GBP without GBP/USD fails closed; with GBP/USD converts cleanly.
    ma_ledger.upsert_quote(db, {
        "asset_class": "forex", "symbol": "EUR/GBP", "bid": 0.8499, "ask": 0.8501, "last": 0.85, "mark": 0.85,
        "quote_time_ms": now_ms, "recv_ts_ms": now_ms, "source": "oanda_practice", "delayed": False, "indicative": False,
    })
    with pytest.raises(ma_ledger.LedgerError, match="USD conversion"):
        ma_ledger.place_order(db, account_id=acc["id"], symbol="EUR/GBP", side="buy", quantity=1000, now=now)
    ma_ledger.upsert_quote(db, {
        "asset_class": "forex", "symbol": "GBP/USD", "bid": 1.2499, "ask": 1.2501, "last": 1.25, "mark": 1.25,
        "quote_time_ms": now_ms, "recv_ts_ms": now_ms, "source": "oanda_practice", "delayed": False, "indicative": False,
    })
    cross_ord = ma_ledger.place_order(db, account_id=acc["id"], symbol="EUR/GBP", side="buy", quantity=1000, now=now)
    assert cross_ord["status"] == "filled"


def test_globex_blackout_stop_limit_kalshi_1c_and_event_settlement(tmp_path, monkeypatch):
    db = tmp_path / "markets_guards.sqlite3"
    database.migrate_database(db)

    # 1) Kalshi 1-cent integer price MUST parse to 0.01, never 0.99!
    assert events_feed._kalshi_price({"yes_bid": 1}, "yes_bid_dollars", "yes_bid") == 0.01
    assert events_feed._kalshi_price({"yes_bid_dollars": "0.01"}, "yes_bid_dollars", "yes_bid") == 0.01

    # 2) Manual futures order during CME Globex maintenance (17:15 ET = 22:15 UTC winter) MUST be blocked!
    maint_now = datetime(2026, 12, 16, 22, 15, tzinfo=UTC)
    maint_ms = int(maint_now.timestamp() * 1000)
    f_acc = ma_ledger.create_account(db, profile_id=PROFILE_ID, asset_class="futures", name="CME", starting_cash=20000)
    ma_ledger.upsert_quote(db, {
        "asset_class": "futures", "symbol": "/MES", "bid": 6000.0, "ask": 6000.25, "last": 6000.0, "mark": 6000.125,
        "quote_time_ms": maint_ms, "recv_ts_ms": maint_ms, "source": "schwab", "delayed": False, "indicative": False,
    })
    with pytest.raises(ma_ledger.LedgerError, match="paused|maintenance|blackout|closed"):
        ma_ledger.place_order(db, account_id=f_acc["id"], symbol="/MES", side="buy", quantity=1, now=maint_now)

    # 3) Stop-limit order at $105/$106 must NOT fill at $110 when market gaps past limit, and must preserve stop_loss!
    open_now = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
    open_ms = int(open_now.timestamp() * 1000)
    c_acc = ma_ledger.create_account(db, profile_id=PROFILE_ID, asset_class="crypto", name="BTC", starting_cash=10000)
    ma_ledger.upsert_quote(db, {
        "asset_class": "crypto", "symbol": "SOL-USD", "bid": 100.0, "ask": 100.1, "last": 100.05, "mark": 100.05,
        "quote_time_ms": open_ms, "recv_ts_ms": open_ms, "source": "coinbase", "delayed": False, "indicative": False,
    })
    sl_ord = ma_ledger.place_order(
        db, account_id=c_acc["id"], symbol="SOL-USD", side="buy", quantity=5,
        order_type="stop_limit", stop_price=105.0, limit_price=106.0, stop_loss=98.0, now=open_now,
    )
    assert sl_ord["status"] == "working"
    # Gap straight to $110 -> triggers stop, converts to working limit at $106, DOES NOT FILL at $110!
    ma_ledger.upsert_quote(db, {
        "asset_class": "crypto", "symbol": "SOL-USD", "bid": 109.9, "ask": 110.1, "last": 110.0, "mark": 110.0,
        "quote_time_ms": open_ms + 1000, "recv_ts_ms": open_ms + 1000, "source": "coinbase", "delayed": False, "indicative": False,
    })
    evs = ma_ledger.check_protective_and_margin(db, now=open_now + timedelta(seconds=1))
    assert (sl_ord["id"], "stop_triggered_resting_limit") in evs
    st_gap = ma_ledger.account_state(db, c_acc["id"])
    assert len(st_gap["positions"]) == 0
    # Pull back to $105.50 -> fills <= $106 and attaches saved stop_loss == 98!
    ma_ledger.upsert_quote(db, {
        "asset_class": "crypto", "symbol": "SOL-USD", "bid": 105.4, "ask": 105.5, "last": 105.45, "mark": 105.45,
        "quote_time_ms": open_ms + 2000, "recv_ts_ms": open_ms + 2000, "source": "coinbase", "delayed": False, "indicative": False,
    })
    evs2 = ma_ledger.check_protective_and_margin(db, now=open_now + timedelta(seconds=2))
    assert (sl_ord["id"], "triggered_fill") in evs2
    st_fill = ma_ledger.account_state(db, c_acc["id"])
    assert len(st_fill["positions"]) == 1
    assert Decimal(st_fill["positions"][0]["avg_entry"]) <= Decimal("106.00")
    assert Decimal(st_fill["positions"][0]["stop_price"]) == Decimal("98")

    # 4) Concurrent second close_position cannot flip into a short!
    pos_id = st_fill["positions"][0]["id"]
    ma_ledger.close_position(db, c_acc["id"], pos_id, now=open_now + timedelta(seconds=3))
    with pytest.raises(ma_ledger.LedgerError, match="not found|already closed"):
        ma_ledger.close_position(db, c_acc["id"], pos_id, now=open_now + timedelta(seconds=4))

    # 5) Event settlement cancels working orders and blocks new entries on settled contract.
    e_acc = ma_ledger.create_account(db, profile_id=PROFILE_ID, asset_class="events", name="Ev", starting_cash=1000)
    ma_ledger.upsert_instrument(db, {"asset_class": "events", "symbol": "KXSETTLE", "display_name": "Test", "venue": "kalshi", "tick_size": "0.01", "qty_step": "1", "event_meta": {"status": "open"}})
    ma_ledger.upsert_quote(db, {"asset_class": "events", "symbol": "KXSETTLE", "bid": 0.48, "ask": 0.50, "last": 0.49, "mark": 0.49, "quote_time_ms": open_ms, "recv_ts_ms": open_ms, "source": "kalshi", "delayed": False, "indicative": False})
    ma_ledger.place_order(db, account_id=e_acc["id"], symbol="KXSETTLE", side="buy_yes", quantity=10, now=open_now)
    working_ev = ma_ledger.place_order(db, account_id=e_acc["id"], symbol="KXSETTLE", side="buy_yes", quantity=5, order_type="limit", limit_price=0.20, now=open_now)
    assert working_ev["status"] == "working"
    settled = ma_ledger.settle_event_contract(db, "KXSETTLE", "yes", now=open_now + timedelta(seconds=10))
    assert settled == 1
    with pytest.raises(ma_ledger.LedgerError, match="settled"):
        ma_ledger.place_order(db, account_id=e_acc["id"], symbol="KXSETTLE", side="buy_yes", quantity=5, now=open_now + timedelta(seconds=11))

    # 6) Multi-asset AI review failure must fail CLOSED (deterministic skip, never auto-approve).
    async def broken_ask(*args, **kwargs):
        return ai_router.AIResult(None, "none", None, False, "daily_cap", 0.0)

    monkeypatch.setattr(ai_router, "ask_json", broken_ask)
    approved, _, _, _ = asyncio.run(ma_engine._tier2_review_if_enabled(
        {"asset_class": "crypto", "strategy": "crypto_trend_vol", "config": {"ai_review": True}},
        "BTC-USD", strat_catalog.StrategyProposal("buy", "test", "test", quantity=0.01),
    ))
    assert approved is False
