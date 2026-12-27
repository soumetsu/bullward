"""Tests for Option A (Unified Auto-Horizon per ticker), live 1d warmup, overnight holds, and multi-day options."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from unittest.mock import patch

import pytest

from backend import (
    automation_engine,
    database,
    decisions,
    exits,
    option_strategy,
    paper_automation as pa,
    recommend,
    risk,
    standing_routes,
    strategy_selection,
)
from backend.observations import SOURCE, record_observation
from backend.paper import ensure_account, stamp, transaction
from backend.sweep import ENGINE_RULES


def _fresh_db(tmp_path: Path) -> Path:
    db = tmp_path / "auto_horizon.sqlite3"
    database.migrate_database(db)
    with transaction(db) as c:
        ensure_account(c, "live", "SPY", None)
    return db


def _seed_scorecard(db: Path, *, symbol: str, horizon: str, interval: str, strategy: str = "ema_cross",
                    passed: bool = True, expectancy: float = 25.0, trades: int = 120):
    net = expectancy * trades
    card = {
        "symbol": symbol,
        "horizon": horizon,
        "interval": interval,
        "strategy": strategy,
        "params": {"short": 8, "long": 21} if strategy == "ema_cross" else {},
        "passed": passed,
        "metrics": {
            "trades": trades,
            "net_pnl": net / 0.65 if passed else -500.0,
            "tax": 0.0,
            "net_pnl_after_tax": net if passed else -500.0,
            "profit_factor": 1.65 if passed else 0.85,
            "max_drawdown_pct": 4.2 if passed else 18.0,
            "folds_positive": 8 if passed else 2,
            "folds_total": 10,
        },
        "checks": [
            {"name": "net_positive_after_tax", "label": "Net P&L after tax > 0", "ok": passed},
            {"name": "profit_factor", "label": "Profit factor", "ok": passed},
            {"name": "max_drawdown", "label": "Max drawdown", "ok": passed},
            {"name": "min_trades", "label": "Minimum trades", "ok": True},
            {"name": "walk_forward_folds", "label": "Walk-forward folds", "ok": passed},
        ],
        "notes": [],
        "spy_benchmark": {"symbol": "SPY", "status": "ok", "beats": passed},
        "engine_rules": ENGINE_RULES,
    }
    sweep = {
        "generated_at": "2026-06-15T12:00:00Z",
        "config": {"horizons": [horizon], "symbols": [symbol]},
        "scorecards": [card],
        "details": {
            f"{symbol}|{horizon}|{interval}|{strategy}": {
                "multiple_testing": {"t_stat": 6.0 if passed else -0.5, "deflated_t": 2.4 if passed else -0.5,
                                     "clears_hurdle": passed},
                "folds": [{"test_net_pnl": 100.0 if passed else -50.0}] * 10,
            }
        },
        "summary": {"ranked": [{"key": f"{symbol}|{horizon}|{interval}|{strategy}", "rank": 1}]},
    }
    recommend.save_sweep(db, sweep)


def test_auto_horizon_assigns_best_horizon_per_ticker_in_single_run(tmp_path):
    db = _fresh_db(tmp_path)
    # GLD passes on swing 1d; SPY passes on intraday 15m; SLV is untested.
    _seed_scorecard(db, symbol="GLD", horizon="swing", interval="1d", strategy="ema_cross", passed=True, expectancy=45.0)
    _seed_scorecard(db, symbol="GLD", horizon="intraday", interval="15m", strategy="ema_cross", passed=False)
    _seed_scorecard(db, symbol="SPY", horizon="intraday", interval="15m", strategy="ema_cross", passed=True, expectancy=18.0)
    _seed_scorecard(db, symbol="SPY", horizon="swing", interval="1d", strategy="ema_cross", passed=False)

    settings = pa.AutomationStart(
        legacy_mode=True,
        selection="auto",
        horizon_mode="auto",
        allow_overnight=True,
        option_expiry_cutoff="day_before",
        universe={"preset": "custom", "included": ["GLD", "SPY", "SLV"], "focus": {"GLD": "high"}},
        interval="15m",
        book="live",
    )
    state = pa.start_automation(db, settings)
    run_id = state["run"]["id"]

    # Schema v13 invariant: automation_run_settings.horizon is NULL for Unified Auto-Horizon.
    with pa._reader(db) as c:
        raw_horizon = c.execute("SELECT horizon FROM automation_run_settings WHERE run = ?", (run_id,)).fetchone()[0]
    assert raw_horizon is None
    assert state["run"]["horizon_mode"] == "auto"
    assert state["run"]["allow_overnight"] is True
    assert state["run"]["option_expiry_cutoff"] == "day_before"

    by_sym = {item["symbol"]: item for item in state["symbols"]}
    assert by_sym["GLD"]["selection"]["horizon"] == "swing"
    assert by_sym["GLD"]["selection"]["interval"] == "1d"
    assert by_sym["GLD"]["selection"]["status"] == "active"
    assert by_sym["GLD"]["focus"] == "high"

    assert by_sym["SPY"]["selection"]["horizon"] == "intraday"
    assert by_sym["SPY"]["selection"]["interval"] == "15m"
    assert by_sym["SPY"]["selection"]["status"] == "active"

    # Untested SLV starts watch-only defaulting to swing 1d when overnight is on.
    assert by_sym["SLV"]["selection"]["horizon"] == "swing"
    assert by_sym["SLV"]["selection"]["interval"] == "1d"
    assert by_sym["SLV"]["selection"]["status"] == "awaiting_confirmation"


def test_auto_horizon_without_overnight_excludes_swing(tmp_path):
    db = _fresh_db(tmp_path)
    _seed_scorecard(db, symbol="GLD", horizon="swing", interval="1d", strategy="ema_cross", passed=True, expectancy=50.0)
    _seed_scorecard(db, symbol="GLD", horizon="intraday", interval="15m", strategy="ema_cross", passed=True, expectancy=15.0)

    results = strategy_selection.start_results(
        db, ["GLD"], horizon="auto", interval="15m", horizon_mode="auto", allow_overnight=False
    )
    assert results[0]["horizon"] == "intraday"
    assert results[0]["interval"] == "15m"


def test_overnight_kill_switch_blocks_opt_in_while_default_allows_auto(tmp_path, monkeypatch):
    db = _fresh_db(tmp_path)
    monkeypatch.delenv("INVEST_ALLOW_OVERNIGHT", raising=False)
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)

    # Auto-horizon with allow_overnight=True succeeds without INVEST_ALLOW_OVERNIGHT=1.
    settings = pa.AutomationStart(
        legacy_mode=True,
        selection="auto",
        horizon_mode="auto",
        allow_overnight=True,
        universe={"preset": "spy_qqq"},
        book="live",
    )
    state = pa.start_automation(db, settings)
    assert state["run"]["allow_overnight"] is True

    # Server-side kill-switch blocks overnight even if requested.
    monkeypatch.setenv("INVEST_DISABLE_OVERNIGHT", "1")
    with pytest.raises(ValueError, match="overnight"):
        pa.start_automation(db, settings)


def test_daily_snapshot_uses_history_bars_warmup_without_lookahead(tmp_path):
    db = _fresh_db(tmp_path)
    # Seed 40 historical daily bars ending before 2026-06-15, PLUS 1 future bar on 2026-06-16 (must NOT leak!).
    start_day = date(2026, 4, 1)
    rows = []
    d = start_day
    price = 200.0
    while d <= date(2026, 6, 16):
        if d.weekday() < 5:
            # 09:30 ET in UTC (EDT = UTC-4 -> 13:30 UTC)
            bar_dt = datetime(d.year, d.month, d.day, 13, 30, tzinfo=UTC)
            rows.append(("GLD", "1d", int(bar_dt.timestamp() * 1000), "schwab", price, price + 1.0, price - 1.0, price + 0.5, 1_000_000, "regular", 1, int(bar_dt.timestamp() * 1000)))
            price += 0.5
        d += timedelta(days=1)
    with transaction(db) as c:
        c.executemany(
            """INSERT OR REPLACE INTO history_bars
               (symbol, interval, ts_ms, source, open, high, low, close, volume, session, adjusted, fetched_at_ms)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )
    # Record RTH observations for 2026-06-15 (13:30 UTC to 19:59 UTC) so today's 1d candle completes at 20:00 UTC.
    day_open = datetime(2026, 6, 15, 13, 30, tzinfo=UTC)
    for minute in (0, 120, 389):
        ts = day_open + timedelta(minutes=minute)
        record_observation(
            db,
            {"id": "GLD", "price": 230.0 + minute * 0.01, "time": int(ts.timestamp() * 1000),
             "bid": 230.0, "ask": 230.05, "provider": "schwab"},
            ts,
        )

    req = decisions.SnapshotRequest(
        symbol="GLD", interval="1d", timestamp=day_open, short=5, long=20, book="live",
    )
    snap = decisions.create_snapshot(db, req, "Schwab", live_claim=True)
    # Must have full warmup from history_bars (>= 25 bars), valid 20-day SMA, and ZERO bars after 2026-06-15!
    assert len(snap["candles"]) >= 25
    assert snap["candles"][-1]["timestamp"] == "2026-06-15T13:30:00Z"
    assert snap["facts"]["sma"]["short"] is not None
    assert snap["facts"]["sma"]["long"] is not None
    assert all(c["timestamp"] <= "2026-06-15T13:30:00Z" for c in snap["candles"])


def test_entry_engine_claims_per_symbol_intervals_and_prioritizes_open_positions(tmp_path):
    db = _fresh_db(tmp_path)
    _seed_scorecard(db, symbol="GLD", horizon="swing", interval="1d", strategy="ema_cross", passed=True)
    _seed_scorecard(db, symbol="SPY", horizon="intraday", interval="15m", strategy="ema_cross", passed=True)
    _seed_scorecard(db, symbol="TLT", horizon="scalp", interval="5m", strategy="ema_cross", passed=True)

    settings = pa.AutomationStart(
        legacy_mode=True,
        selection="auto",
        horizon_mode="auto",
        allow_overnight=True,
        universe={"preset": "custom", "included": ["GLD", "SPY", "TLT"], "focus": {"GLD": "high", "TLT": "low"}},
        book="live",
    )
    state = pa.start_automation(db, settings)
    run_id = state["run"]["id"]

    # Insert an active managed position on low-focus TLT -> TLT MUST jump ahead of high-focus GLD!
    with transaction(db) as c:
        c.execute(
            """INSERT INTO automation_positions
               (id, run, book, symbol, code, instrument, venue, quantity, entry_price, exit_plan,
                sizing, gates, created_at, opened_at, status)
               VALUES (?, ?, 'live', 'TLT', 'TLT', 'stock', 'local', 10, '90.00', '{}', '{}', '{}',
                       '2026-06-15T14:00:00Z', '2026-06-15T14:00:00Z', 'open')""",
            ("pos-tlt-1", run_id),
        )

    runs = automation_engine.active_runs(db)
    assert len(runs) == 1
    run = runs[0]
    assert run["symbols"] == ["TLT", "GLD", "SPY"]
    assert automation_engine.symbol_interval(db, run, "GLD") == "1d"
    assert automation_engine.symbol_interval(db, run, "SPY") == "15m"
    assert automation_engine.symbol_interval(db, run, "TLT") == "5m"

    # SelectionSupervisor.due also puts TLT (open position) strictly first, then GLD (high), then SPY (normal).
    sup = strategy_selection.SelectionSupervisor()
    due = sup.due(db, runs)
    assert [sym for _, sym, _ in due] == ["TLT", "GLD", "SPY"]


def test_selection_ai_payload_includes_focus_category_and_in_position(tmp_path):
    db = _fresh_db(tmp_path)
    _seed_scorecard(db, symbol="GLD", horizon="swing", interval="1d", strategy="ema_cross", passed=True)
    seen_payloads = []

    async def fake_ask(task, *, instructions, payload, schema, timeout=None):
        seen_payloads.append((task, payload))
        if task == "strategy_check":
            return type("R", (), {
                "output": strategy_selection.StrategyCheck(
                    regime="trend", catalyst="clear",
                    candidates=[strategy_selection.CandidateFit(strategy="ema", fit=0.9, reason="strong trend")],
                    summary="GLD trend aligns with EMA.",
                ),
                "provider": "deepseek", "model": "mock-ds", "fallback": False, "error": None, "est_cost_usd": 0.0001,
            })()
        return type("R", (), {
            "output": strategy_selection.StrategyPick(
                strategies=[strategy_selection.PickedStrategy(strategy="ema")],
                rationale="Picked EMA for high-priority GLD.",
            ),
            "provider": "openai", "model": "mock-oai", "fallback": False, "error": None, "est_cost_usd": 0.0005,
        })()

    result = asyncio.run(strategy_selection.select(
        db, symbol="GLD", horizon="auto", interval="15m",
        use_ai=True, ask=fake_ask, horizon_mode="auto", allow_overnight=True,
        focus="high", category="precious_metals", in_position=True,
    ))
    assert result["horizon"] == "swing"
    assert result["interval"] == "1d"
    assert result["source"] == "ai"
    check_payload = dict(seen_payloads)["strategy_check"]
    assert check_payload["owner_focus"] == "high"
    assert check_payload["category"] == "precious_metals"
    assert check_payload["in_position"] is True
    assert "swing" in check_payload["horizon_summary"]


def test_option_expiry_targeting_and_day_before_cutoff_with_0dte_invariant():
    # Wednesday 2026-06-17 11:00 ET (15:00 UTC)
    now = datetime(2026, 6, 17, 15, 0, tzinfo=UTC)
    dates = ["2026-06-17", "2026-06-19", "2026-06-26", "2026-07-17", "2026-08-21"]

    # Swing targets ~30 DTE (14..60 DTE) -> 2026-07-17 (30 DTE).
    assert option_strategy.choose_expiry(dates, now=now, horizon="swing") == "2026-07-17"
    # Intraday targets ~6 DTE (2..21 DTE) -> 2026-06-26 (9 DTE) vs 2026-06-19 (2 DTE): |9-6|=3 < |2-6|=4.
    assert option_strategy.choose_expiry(dates, now=now, horizon="intraday") == "2026-06-26"
    # Scalp without 0DTE picks nearest >=1 DTE -> 2026-06-19 (2 DTE).
    assert option_strategy.choose_expiry(dates, now=now, horizon="scalp", allow_0dte=False) == "2026-06-19"

    # Multi-day contract (expiry Friday 2026-07-17) with day_before cutoff -> Thursday 2026-07-16 15:30 ET.
    cutoff_multi = risk.option_time_cutoff("2026-07-17", mode="day_before", now=now)
    assert cutoff_multi.date() == date(2026, 7, 16)
    assert (cutoff_multi.hour, cutoff_multi.minute) == (15, 30)

    # Monday expiry (2026-06-22) skips weekend -> Friday 2026-06-19 15:30 ET (Juneteenth 2026-06-19 is a NYSE holiday!
    # So previous_trading_day MUST skip Juneteenth and land on Thursday 2026-06-18!).
    cutoff_monday = risk.option_time_cutoff("2026-06-22", mode="day_before", now=now)
    assert cutoff_monday.date() == date(2026, 6, 18)
    assert (cutoff_monday.hour, cutoff_monday.minute) == (15, 30)

    # 0DTE invariant: ALWAYS flattens today at 15:30 ET even if day_before mode is requested.
    cutoff_0dte = risk.option_time_cutoff("2026-06-17", mode="day_before", now=now)
    assert cutoff_0dte.date() == date(2026, 6, 17)
    assert (cutoff_0dte.hour, cutoff_0dte.minute) == (15, 30)

    # Reject a 1-DTE contract already past its 15:30 ET day-before safety cutoff (Thu 2026-06-25 15:35 ET -> Fri 2026-06-26).
    late_thu = datetime(2026, 6, 25, 19, 35, tzinfo=UTC)  # 15:35 EDT
    now_ms = int(late_thu.timestamp() * 1000)
    one_dte_quote = {
        "symbol": "GLD260626C00230000", "underlying": "GLD", "expiry": "2026-06-26", "kind": "CALL", "strike": 230.0,
        "bid": 2.10, "ask": 2.20, "bid_size": 25, "ask_size": 25, "volume": 500, "open_interest": 1000,
        "quote_time_ms": now_ms - 1000, "recv_ts_ms": now_ms, "delayed": False, "delay": 0,
    }
    chosen, _, rejected = option_strategy.select_contract(
        [one_dte_quote], "CALL", 230.0, now=late_thu, spot_time_ms=now_ms - 1000, expiry_cutoff_mode="day_before",
    )
    assert chosen is None
    assert "expiry_cutoff_passed" in rejected["GLD260626C00230000"]


def test_standing_settings_update_supports_universe_and_protects_open_positions(tmp_path):
    db = _fresh_db(tmp_path)
    settings = pa.AutomationStart(
        legacy_mode=True,
        selection="auto",
        horizon_mode="auto",
        allow_overnight=True,
        universe={"preset": "curated"},
        book="live",
    )
    state = pa.start_automation(db, settings)
    run_id = state["run"]["id"]

    # Switch to SPY & QQQ only when flat -> succeeds cleanly.
    updated = standing_routes.update_settings(
        db, run_id,
        standing_routes.SettingsEdit(
            expected_version=1,
            universe={"preset": "spy_qqq", "focus": {"SPY": "high"}},
            allow_overnight=False,
        ),
    )
    assert updated["version"] == 2
    assert updated["settings"]["symbols"] == ["SPY", "QQQ"]
    assert updated["settings"]["allow_overnight"] is False

    # Open a position on SPY -> attempting to exclude SPY is rejected.
    with transaction(db) as c:
        c.execute(
            """INSERT INTO automation_positions
               (id, run, book, symbol, code, instrument, venue, quantity, entry_price, exit_plan,
                sizing, gates, created_at, opened_at, status)
               VALUES ('pos-spy', ?, 'live', 'SPY', 'SPY', 'stock', 'local', 5, '500.00', '{}', '{}', '{}',
                       '2026-06-15T14:00:00Z', '2026-06-15T14:00:00Z', 'open')""",
            (run_id,),
        )
    with pytest.raises(ValueError, match="managed positions"):
        standing_routes.update_settings(
            db, run_id,
            standing_routes.SettingsEdit(
                expected_version=2,
                universe={"preset": "spy_qqq", "excluded": ["SPY"]},
            ),
        )


def test_small_portfolio_options_override_allows_one_contract_with_hard_caps(tmp_path):
    from decimal import Decimal
    now = datetime(2026, 6, 17, 15, 0, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)
    quote = {
        "symbol": "GLD260717C00230000", "underlying": "GLD", "expiry": "2026-07-17", "kind": "CALL", "strike": 230.0,
        "bid": 3.95, "ask": 4.00, "bid_size": 25, "ask_size": 25, "volume": 500, "open_interest": 1000,
        "quote_time_ms": now_ms - 1000, "recv_ts_ms": now_ms, "delayed": False, "delay": 0,
    }
    # $2,000 portfolio (< $6,000): standard balanced sizing (1% = $20 risk budget vs ~$142 stop risk) -> 0 contracts.
    off = option_strategy.size_and_plan(
        quote, Decimal("4.00"), Decimal("2000"), risk_pct=0.01, now=now, buying_power=Decimal("2000"),
        max_position_pct=0.20, small_portfolio_override=False,
    )
    assert off["quantity"] == 0
    assert off["sizing"]["small_portfolio_override"] is False

    # With override ON: allows strictly 1 contract ($400 = 20% of equity <= 50% ceiling) and records warning.
    on = option_strategy.size_and_plan(
        quote, Decimal("4.00"), Decimal("2000"), risk_pct=0.01, now=now, buying_power=Decimal("2000"),
        max_position_pct=0.20, small_portfolio_override=True,
    )
    assert on["quantity"] == 1
    assert on["sizing"]["small_portfolio_override"] is True
    assert on["sizing"]["effective_notional_pct"] == 20.0
    assert "Small-portfolio" in on["sizing"]["warning"]

    # Hard 50% single-contract ceiling STILL blocks an oversized contract ($1,200 > 50% of $2,000).
    too_big = option_strategy.size_and_plan(
        dict(quote, bid=11.90, ask=12.00), Decimal("12.00"), Decimal("2000"), risk_pct=0.01, now=now,
        buying_power=Decimal("2000"), max_position_pct=0.20, small_portfolio_override=True,
    )
    assert too_big["quantity"] == 0
    assert "50%" in too_big["sizing"]["reason"]

    # Cash / buying power STILL strictly enforced ($300 cash < $400 contract cost).
    no_cash = option_strategy.size_and_plan(
        quote, Decimal("4.00"), Decimal("2000"), risk_pct=0.01, now=now, buying_power=Decimal("300"),
        max_position_pct=0.20, small_portfolio_override=True,
    )
    assert no_cash["quantity"] == 0
    assert no_cash["sizing"]["limited_by"] == "cash"

    # Portfolios >= $6,000 do NOT trigger the small-portfolio override.
    large = option_strategy.size_and_plan(
        dict(quote, bid=19.90, ask=20.00), Decimal("20.00"), Decimal("7000"), risk_pct=0.01, now=now,
        buying_power=Decimal("7000"), max_position_pct=0.20, small_portfolio_override=True,
    )
    assert large["quantity"] == 0
    assert large["sizing"]["small_portfolio_override"] is False

    # Pre-order notional guard (_position_size_refusal) honors the active run's override ONLY for 1 contract < $6,000.
    db = _fresh_db(tmp_path)
    state = pa.start_automation(
        db,
        pa.AutomationStart(
            legacy_mode=True,
            selection="auto", horizon_mode="auto", allow_overnight=True, options=True,
            small_portfolio_options_override=True, universe={"preset": "spy_qqq"}, book="live",
        ),
    )
    assert state["run"]["small_portfolio_options_override"] is True
    with pa._reader(db) as c:
        # Default live book starts at $1,000 cash (< $6,000): 1 contract at $3.50 ($350 = 35% <= 50%) is permitted!
        assert pa._position_size_refusal(c, "live", price=3.50, qty=1, option=True) is None
        # 2 contracts ($700) or 1 contract over 50% ($6.00 = $600 = 60%) is still rejected!
        assert pa._position_size_refusal(c, "live", price=3.50, qty=2, option=True) is not None
        assert pa._position_size_refusal(c, "live", price=6.00, qty=1, option=True) is not None


def test_watchlist_delete_route(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend import lists, workspace

    db = _fresh_db(tmp_path)
    ws = workspace.workspace(db)
    profile_id = ws["profiles"][0]["id"]
    app = FastAPI()
    app.state.feed = type("Feed", (), {"db_path": db})()
    app.include_router(lists.router)
    client = TestClient(app)

    created = client.post(f"/api/profiles/{profile_id}/watchlists", json={"name": "Metals", "symbols": ["GLD", "SLV"]})
    assert created.status_code == 200
    wl_id = created.json()["id"]
    assert len(client.get(f"/api/profiles/{profile_id}/watchlists").json()) == 1

    deleted = client.delete(f"/api/profiles/{profile_id}/watchlists/{wl_id}")
    assert deleted.status_code == 204
    assert client.get(f"/api/profiles/{profile_id}/watchlists").json() == []
    assert client.delete(f"/api/profiles/{profile_id}/watchlists/{wl_id}").status_code == 404


def test_webull_stock_entry_preserves_frozen_auto_horizon_exit_profile(tmp_path):
    """High #1: Auto-Horizon Webull stock validation & reservation must use the frozen ticker exit_profile."""
    from unittest.mock import patch
    from backend import venues

    db = _fresh_db(tmp_path)
    state = pa.start_automation(
        db,
        pa.AutomationStart(
            legacy_mode=True,
            selection="auto", horizon_mode="auto", allow_overnight=False,
            universe={"preset": "spy_qqq"}, book="live", interval="15m",
        ),
    )
    run_id = state["run"]["id"]
    now = datetime(2026, 12, 18, 16, 0, tzinfo=UTC)  # 11:00 ET
    ms = risk.to_ms(now)
    bars = [dict(timestamp=f"2026-12-18T15:{i:02}:00Z", high=501.0, low=499.0, close=500.0) for i in range(20)]
    facts = dict(
        symbol="SPY", interval="15m", close=500.0, candle_timestamp=bars[-1]["timestamp"],
        market_data="observed", sma={"crossover": "up", "short": 501.0, "long": 499.0, "short_window": 5, "long_window": 10},
        account=dict(book="live", value="25000", cash="25000", option_power="25000", shares=0, positions=[]),
    )
    snapshot = {"id": "snap-wb-stock", "facts": facts, "candles": bars, "missing": []}
    with pa.transaction(db) as c:
        c.execute("INSERT INTO decision_snapshots VALUES (?, ?)", (snapshot["id"], json.dumps(snapshot)))
        c.execute(
            "INSERT INTO sandbox_book VALUES ('live', 'acct-wb', ?)",
            (json.dumps({"cash": "25000", "value": "25000", "option_power": "25000", "position_details": []}),),
        )
        base_cfg = pa._settings(c, run_id)
    record_observation(
        db,
        {"id": "SPY", "symbol": "SPY", "bid": 499.95, "ask": 500.05, "bid_size": 100, "ask_size": 100,
         "last": 500.0, "price": "500.00", "quote_time_ms": ms, "recv_ts_ms": ms, "time": ms},
        now,
    )
    assert base_cfg["exit_profile"] is None

    sym_cfg = pa._symbol_cfg(base_cfg, selection={"horizon": "intraday", "interval": "15m"}, interval="15m")
    assert sym_cfg["exit_profile"]["flatten"] == "session_close"
    pa._finish_enrich(db, snapshot, sym_cfg, {}, "up", options=False, level="balanced", basis=None, live=True)

    with pa.transaction(db) as c:
        run = pa._run(c, run_id)
        c.execute(
            """INSERT INTO paper_automation_jobs
               (id, run_id, book, symbol, interval, strategy, candle, cutoff, status, snapshot_id)
               VALUES ('job-wb-1', ?, 'live', 'SPY', '15m', ?, ?, ?, 'routing', ?)""",
            (run_id, run["strategy"], bars[-1]["timestamp"], now.isoformat(), snapshot["id"]),
        )

    # Validation at 15:52 ET (inside 5-min session-close lead) MUST reject using frozen intraday profile!
    late = datetime(2026, 12, 18, 20, 52, tzinfo=UTC)
    with pa.transaction(db) as c:
        c.execute("UPDATE paper_automation_jobs SET cutoff=? WHERE id='job-wb-1'", (late.isoformat(),))
    late_clock = type("C", (), {"now": staticmethod(lambda tz=None: late), "fromisoformat": datetime.fromisoformat})
    with pa._reader(db) as c, patch.object(pa, "datetime", late_clock), patch.object(venues, "datetime", late_clock):
        with pytest.raises(ValueError, match="No new entries"):
            venues._check_automation_order(c, "job-wb-1", "live", "SPY", False, "BUY", 1, price=Decimal("500"))

    # Post-route reservation (after ticket is recorded) MUST attach exit_state with flatten='session_close' and allow_overnight=False!
    with pa.transaction(db) as c:
        c.execute(
            """INSERT INTO tickets VALUES ('tkt-wb-1', 'live', 'SPY', 'BUY', 1, '500.00', 'submitted', ?, 'job-wb-1')""",
            (now.isoformat(),),
        )
        assert pa._reserve_routed_position(c, run_id, "job-wb-1") is True
        pos = c.execute("SELECT * FROM automation_positions WHERE entry_job='job-wb-1'").fetchone()
    assert pos is not None
    assert pos["exit_state"] is not None
    ex_state = json.loads(pos["exit_state"])
    assert ex_state["horizon"] == "intraday"
    assert ex_state["profile"]["flatten"] == "session_close"
    assert ex_state["allow_overnight"] is False


def test_option_plans_enforce_earliest_cutoff_and_reject_expiry_day(tmp_path):
    """High #2: Options take earliest of session/scalp/day_before cutoffs, enforce at dispatch, and drop expiry_day."""
    from unittest.mock import patch
    from pydantic import ValidationError
    from backend import option_chain, standing_routes, venues

    # New runs and standing edits cannot select expiry_day.
    with pytest.raises(ValidationError):
        pa.AutomationStart(selection="auto", option_expiry_cutoff="expiry_day")
    with pytest.raises(ValidationError):
        standing_routes.SettingsEdit(option_expiry_cutoff="expiry_day")

    db = _fresh_db(tmp_path)
    at = datetime(2026, 12, 18, 17, 0, tzinfo=UTC)  # Fri 2026-12-18 12:00 ET
    ms = risk.to_ms(at)
    bars = [dict(timestamp=f"2026-12-18T16:{i:02}:00Z", high=501.0, low=499.0, close=500.0) for i in range(20)]
    facts = dict(
        symbol="SPY", interval="15m", sma={"crossover": "up"}, candle_timestamp=bars[-1]["timestamp"],
        account=dict(value="25000", cash="25000", option_power="25000", positions=[]),
    )

    # Case 1: Intraday multi-day option (6 DTE) with allow_overnight=False MUST flatten TODAY at 15:55 ET!
    q_multi = dict(
        option_chain.contract("SPY261224C00500000"), bid=2.00, ask=2.04, bid_size=50, ask_size=50,
        volume=5000, open_interest=6000, delta=0.45, time=ms, quote_time_ms=ms,
    )
    cfg_intraday_flat = dict(
        allow_0dte=False, risk_overrides={}, horizon="intraday", allow_overnight=False,
        option_expiry_cutoff="day_before",
        exit_profile=exits.default_profile("intraday").to_dict(),
    )
    with patch.object(option_chain, "chain", return_value=dict(spot=500.0, spot_time=ms, dates=["2026-12-24"], contracts=[q_multi])), \
            patch.object(option_chain, "executable", return_value=Decimal("2.04")):
        plan_intraday = pa._option_plan(db, facts, cfg_intraday_flat, "balanced", "up", now=at, snapshot={"candles": bars})
    assert plan_intraday["action"] == "buy"
    cut_intraday = datetime.fromisoformat(plan_intraday["exit_plan"]["time_cutoff"]).astimezone(UTC)
    assert cut_intraday == datetime(2026, 12, 18, 20, 55, tzinfo=UTC)  # 15:55 ET same day!

    # Case 2: Scalp 1DTE option on day before expiry (Fri Dec 18 for Mon Dec 21) with day_before cutoff MUST use 15:30 ET!
    q_1dte = dict(
        option_chain.contract("SPY261221C00500000"), bid=2.00, ask=2.04, bid_size=50, ask_size=50,
        volume=5000, open_interest=6000, delta=0.45, time=ms, quote_time_ms=ms,
    )
    cfg_scalp = dict(
        allow_0dte=False, risk_overrides={}, horizon="scalp", allow_overnight=False,
        option_expiry_cutoff="day_before",
        exit_profile=exits.default_profile("scalp").to_dict(),
    )
    scalp_facts = dict(facts, interval="1m")
    with patch.object(option_chain, "chain", return_value=dict(spot=500.0, spot_time=ms, dates=["2026-12-21"], contracts=[q_1dte])), \
            patch.object(option_chain, "executable", return_value=Decimal("2.04")):
        plan_scalp = pa._option_plan(db, scalp_facts, cfg_scalp, "balanced", "up", now=at, snapshot={"candles": bars})
    assert plan_scalp["action"] == "buy"
    cut_scalp = datetime.fromisoformat(plan_scalp["exit_plan"]["time_cutoff"]).astimezone(UTC)
    assert cut_scalp == datetime(2026, 12, 18, 20, 30, tzinfo=UTC)  # 15:30 ET beats 15:55 ET scalp cutoff!

    # Case 3: Dispatch check rejects a frozen option plan whose cutoff misses the mandatory same-day flatten!
    state = pa.start_automation(
        db,
        pa.AutomationStart(
            legacy_mode=True,
            selection="auto", horizon_mode="auto", allow_overnight=False, options=True,
            universe={"preset": "spy_qqq"}, book="live", interval="15m",
        ),
    )
    run_id = state["run"]["id"]
    stale_plan = risk.build_exit_plan(2.04, stop_pct=0.35, expiry="2026-12-24", now=at).to_dict()
    bad_facts = dict(
        symbol="SPY", interval="15m", close=500.0, candle_timestamp=bars[-1]["timestamp"],
        entry_policy={"horizon_mode": "auto", "horizon": "intraday", "allow_overnight": False,
                      "option_expiry_cutoff": "day_before", "exit_profile": exits.default_profile("intraday").to_dict()},
        allowed_order={"action": "buy", "code": "SPY261224C00500000", "instrument": "option", "max_quantity": 2, "position_id": None},
        option_plan={"code": "SPY261224C00500000", "exit_plan": stale_plan},
    )
    with pa.transaction(db) as c:
        run = pa._run(c, run_id)
        c.execute("INSERT INTO decision_snapshots VALUES ('snap-opt-bad', ?)", (json.dumps({"facts": bad_facts}),))
        c.execute(
            """INSERT INTO paper_automation_jobs
               (id, run_id, book, symbol, interval, strategy, candle, cutoff, status, snapshot_id)
               VALUES ('job-opt-bad', ?, 'live', 'SPY', '15m', ?, ?, ?, 'routing', 'snap-opt-bad')""",
            (run_id, run["strategy"], bars[-1]["timestamp"], at.isoformat()),
        )
    clock_cls = type("C", (), {"now": staticmethod(lambda tz=None: at), "fromisoformat": datetime.fromisoformat})
    with pa._reader(db) as c, patch.object(pa, "datetime", clock_cls), patch.object(venues, "datetime", clock_cls):
        with pytest.raises(ValueError, match="mandatory session or pre-expiry flatten cutoff"):
            venues._check_automation_order(c, "job-opt-bad", "live", "SPY261224C00500000", True, "BUY", 1, quote=q_multi)


def test_timeframe_switch_re_seeds_and_never_manufactures_buy_signal(tmp_path):
    """High #3: Switching intervals (1d bearish -> 15m already bullish) re-seeds instead of fabricating an entry."""
    from unittest.mock import patch

    db = _fresh_db(tmp_path)
    state_by_interval = {"1d": -1, "15m": 1}

    def eval_for_interval(interval):
        def _eval(spec, bars):
            return {"signal": state_by_interval[interval], "regime": "trend", "ready": True, "reasons": ["test"]}
        return _eval

    selection_1d = {"status": "active", "horizon": "swing", "interval": "1d", "active": [{"strategy": "ema", "params": {}}]}
    selection_15m = {"status": "active", "horizon": "intraday", "interval": "15m", "active": [{"strategy": "ema", "params": {}}]}
    snap_1d = {"facts": {"interval": "1d", "candle_timestamp": "2026-12-17T21:00:00Z", "account": {"shares": 0}},
               "candles": [], "missing": []}
    snap_15m = {"facts": {"interval": "15m", "candle_timestamp": "2026-12-18T15:00:00Z", "account": {"shares": 0}},
                "candles": [], "missing": []}

    with patch.object(pa, "_finish_enrich"):
        with patch.object(pa.indicators, "evaluate_strategy", side_effect=eval_for_interval("1d")):
            rec_1d, _, _ = pa._enrich_auto(db, snap_1d, {}, selection=selection_1d, held=[], previous=None,
                                           options=False, level="balanced")
        assert rec_1d["interval"] == "1d"

        # Timeframe switches to 15m where EMA is ALREADY bullish (+1): must re-seed (crossover=None), NOT fire 'up'!
        with patch.object(pa.indicators, "evaluate_strategy", side_effect=eval_for_interval("15m")):
            rec_15m_seed, cross_switch, _ = pa._enrich_auto(
                db, snap_15m, {}, selection=selection_15m, held=[], previous=rec_1d,
                options=False, level="balanced",
            )
        assert cross_switch is None
        assert rec_15m_seed["reseeded"] is True
        assert rec_15m_seed["interval"] == "15m"

        # Subsequent genuine transition within 15m (-1 -> +1) DOES fire 'up'.
        state_by_interval["15m"] = -1
        with patch.object(pa.indicators, "evaluate_strategy", side_effect=eval_for_interval("15m")):
            rec_15m_bear, _, _ = pa._enrich_auto(
                db, snap_15m, {}, selection=selection_15m, held=[], previous=rec_15m_seed,
                options=False, level="balanced",
            )
        state_by_interval["15m"] = 1
        with patch.object(pa.indicators, "evaluate_strategy", side_effect=eval_for_interval("15m")):
            _, cross_genuine, _ = pa._enrich_auto(
                db, snap_15m, {}, selection=selection_15m, held=[], previous=rec_15m_bear,
                options=False, level="balanced",
            )
        assert cross_genuine == "up"


def test_pre_open_and_resume_preserve_per_ticker_horizon_and_switch_policy_tracks_timeframe(tmp_path):
    """Medium #4: Standing pre-open & resume preserve per-ticker swing/1d selection; dwell & switches track timeframe."""
    from backend import run_pause, standing

    db = _fresh_db(tmp_path)
    # Seed SPY with a passing swing/1d scorecard and a failing intraday/15m scorecard.
    _seed_scorecard(db, symbol="SPY", horizon="swing", interval="1d", strategy="ema_cross", passed=True, expectancy=18.0)
    _seed_scorecard(db, symbol="SPY", horizon="intraday", interval="15m", strategy="macd", passed=False, expectancy=-4.0)

    state = pa.start_automation(
        db,
        pa.AutomationStart(
            legacy_mode=True,
            selection="auto", horizon_mode="auto", allow_overnight=True,
            universe={"preset": "spy_qqq"}, book="live", interval="15m",
        ),
    )
    run_id = state["run"]["id"]
    initial = strategy_selection.current(db, run_id, "SPY")
    assert (initial["horizon"], initial["interval"]) == ("swing", "1d")

    now = datetime(2026, 12, 18, 14, 25, tzinfo=UTC)  # 09:25 ET pre-open
    # 1. Resume _reselect must keep swing/1d (not rewrite to fallback intraday/15m).
    with pa._reader(db) as c:
        cfg = dict(pa._settings(c, run_id), interval="15m")
    reselected = run_pause._reselect(db, run_id, cfg, ["SPY"], now)
    assert reselected[0][0]["horizon"] == "swing"
    assert reselected[0][0]["interval"] == "1d"

    # 2. Standing _prepare must also preserve swing/1d on pre_open_seed.
    bounds = (datetime(2026, 12, 18, 14, 30, tzinfo=UTC), datetime(2026, 12, 18, 21, 0, tzinfo=UTC))
    with pa._reader(db) as c:
        run_row = dict(pa._run(c, run_id))
    run_row.update(selection="auto", symbols=["SPY"])
    standing._prepare(db, run_row, now, bounds)
    after_prepare = strategy_selection.current(db, run_id, "SPY")
    assert (after_prepare["horizon"], after_prepare["interval"]) == ("swing", "1d")

    # 3. strategy_selection.insert treats a timeframe change (even same strategy 'ema') as changed=True.
    proposed_15m = {k: v for k, v in after_prepare.items() if k != "revision"}
    proposed_15m.update(horizon="intraday", interval="15m", chosen_at="2026-12-18T15:30:00Z")
    with pa.transaction(db) as c:
        # 4. standing.switch_policy blocks premature timeframe switch during swing dwell & restores swing/1d!
        checked = standing.switch_policy(
            c, run_id, after_prepare, dict(proposed_15m, revision="stale-intraday-rev"),
            datetime(2026, 12, 18, 15, 30, tzinfo=UTC), "schedule",
        )
        assert checked["error"] == "switch:intraday confirmation"
        assert (checked["horizon"], checked["interval"]) == ("swing", "1d")
        # Inserting the blocked result succeeds cleanly because revision was refreshed for swing.
        kept_state = strategy_selection.insert(c, run_id, checked, trigger="schedule", previous=after_prepare)
        assert kept_state["changed"] is False

        # Direct insert of an actual timeframe change marks changed=True so daily switch limits count it.
        switched = strategy_selection.insert(c, run_id, proposed_15m, trigger="owner", previous=after_prepare)
        assert switched["changed"] is True
        assert switched["since"] == "2026-12-18T15:30:00Z"


def test_strategy_check_max_tokens_and_deepseek_priority_fields():
    """strategy_check must allow enough output tokens for all 13 candidate fit checks without length truncation."""
    from backend import ai_router

    spec = ai_router.TASKS["strategy_check"]
    assert spec.max_tokens >= 1600
    assert spec.timeout >= 25.0
    clean = ai_router.deepseek_payload("strategy_check", {
        "symbol": "GLD", "interval": "1d", "horizon": "swing",
        "owner_focus": "high", "category": "precious_metals", "in_position": True,
        "account_id": "secret-should-drop",
    })
    assert clean["owner_focus"] == "high"
    assert clean["category"] == "precious_metals"
    assert clean["in_position"] is True
    assert "account_id" not in clean


def test_history_chunked_store_fetch_and_sqlite_busy_timeout(tmp_path):
    """Chunked history_bars writes persist all rows across short transactions and paper.transaction sets busy_timeout."""
    from backend import history

    db = _fresh_db(tmp_path)
    with transaction(db) as c:
        busy_ms = c.execute("PRAGMA busy_timeout").fetchone()[0]
    assert busy_ms == database.BUSY_TIMEOUT_MS

    base_ms = int(datetime(2026, 6, 1, 13, 30, tzinfo=UTC).timestamp() * 1000)
    total = history.WRITE_BATCH_SIZE + 350
    bars = [
        {"symbol": "GLD", "interval": "1m", "ts_ms": base_ms + i * 60_000, "source": "schwab",
         "open": 220.0, "high": 221.0, "low": 219.5, "close": 220.5, "volume": 1000.0,
         "session": "regular", "adjusted": True}
        for i in range(total)
    ]
    written = history.store_fetch(db, "GLD", "1m", "schwab", bars, (base_ms, base_ms + total * 60_000), base_ms)
    assert written == total
    cov = history.read_coverage(db, "GLD", "1m", "schwab")
    assert cov == [(base_ms, base_ms + total * 60_000)]
    stored = history.read_bars(db, "GLD", "1m", base_ms, base_ms + total * 60_000, "schwab")
    assert len(stored) == total


def test_refresh_registry_saves_incremental_unit_scorecards(tmp_path):
    """Completed units in RefreshRegistry persist scorecards immediately without waiting for the entire sweep."""
    db = _fresh_db(tmp_path)
    seen_mid_sweep = []

    async def fake_runner(symbols, horizon_names, **options):
        card = {
            "symbol": "GLD", "horizon": "swing", "interval": "1d", "strategy": "ema_cross",
            "params": {"short": 9, "long": 21}, "passed": True,
            "metrics": {"trades": 120, "net_pnl": 1500.0, "tax": 0.0, "net_pnl_after_tax": 975.0,
                        "profit_factor": 1.7, "max_drawdown_pct": 4.0, "folds_positive": 8, "folds_total": 10},
            "checks": [{"name": "net_positive_after_tax", "label": "Net P&L after tax > 0", "ok": True}],
            "notes": [],
        }
        detail = {"key": "GLD|swing|1d|ema_cross", "folds": [{"test_net_pnl": 100.0}], "multiple_testing": {"deflated_t": 2.1}}
        options["progress"]("GLD|swing", [{"scorecard": card, "detail": detail}])
        # Mid-sweep check: GLD must already be readable in strategy_scorecards before fake_runner returns!
        seen_mid_sweep.append(recommend.scorecard_coverage(db, ["GLD"])["GLD"]["scored"])
        return {
            "generated_at": "2026-12-22T15:00:00Z",
            "config": {"horizons": ["swing"], "symbols": ["GLD"]},
            "scorecards": [card],
            "details": {detail["key"]: detail},
            "summary": {"total": 1, "passed": 1, "none_pass": False, "ranked": [{"key": detail["key"], "rank": 1}]},
        }

    registry = recommend.RefreshRegistry(fake_runner)

    async def run():
        job, _ = registry.start(db, recommend.parse_refresh({"horizon": "swing", "symbols": ["GLD"]}))
        await registry.tasks[job["job_id"]]
        return registry.get(job["job_id"])

    finished = asyncio.run(run())
    assert seen_mid_sweep == [True]
    assert finished["status"] == "done"
    assert recommend.scorecard_coverage(db, ["GLD"])["GLD"]["passing"] == 1



