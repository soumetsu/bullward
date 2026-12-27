"""Tests for multi-factor ticker ranking, option contract liquidity, overlap detection, and Auto membership."""

import asyncio
from datetime import UTC, datetime, timedelta
import json
import math

import pytest

from backend import ai_router, exits, paper_automation as pa, quick_scanner, risk, scanner_membership, ticker_ranking
from backend.paper import transaction
from backend.workspace import DEFAULT_PROFILE_ID


def _candidate(symbol, *, score=5, dollar_volume=25_000_000, relative_volume=2.0,
               spread_pct=0.02, atr_pct=1.1, relative_strength_pct=1.4,
               signals=None, breakout=None, label=None, bar_time="2026-12-17T16:00:00+00:00"):
    return {
        "symbol": symbol,
        "bar_time": bar_time,
        "score": score,
        "dollar_volume": dollar_volume,
        "relative_volume": relative_volume,
        "spread_pct": spread_pct,
        "atr_pct": atr_pct,
        "relative_strength_pct": relative_strength_pct,
        "signals": signals or {"ema_cross": "up"},
        "breakout": breakout,
        "label": label or {"attention": 0.85, "regime": "trend", "catalyst": False, "reason": "Clean trend.", "strategy": "ema_cross"},
    }


def test_canonical_overlap_qqq_vs_qqqm_prefers_better_execution_and_explains():
    qqq = _candidate("QQQ", dollar_volume=80_000_000, spread_pct=0.01, relative_strength_pct=1.5)
    qqqm = _candidate("QQQM", dollar_volume=6_000_000, spread_pct=0.05, relative_strength_pct=1.5)
    spy = _candidate("SPY", dollar_volume=120_000_000, spread_pct=0.01, relative_strength_pct=0.2)
    voo = _candidate("VOO", dollar_volume=15_000_000, spread_pct=0.04, relative_strength_pct=0.2)

    ranked = ticker_ranking.rank_instruments([qqqm, qqq, voo, spy])
    by_sym = {row["symbol"]: row for row in ranked}

    assert by_sym["QQQ"]["excluded"] is False
    assert "QQQM" in by_sym["QQQ"]["selection_reason"]
    assert by_sym["QQQM"]["excluded"] is True
    assert by_sym["QQQM"]["overlaps_with"] == "QQQ"
    assert "Nasdaq-100" in by_sym["QQQM"]["excluded_reason"]
    assert "tighter spread" in by_sym["QQQM"]["excluded_reason"]

    assert by_sym["SPY"]["excluded"] is False
    assert by_sym["VOO"]["excluded"] is True
    assert by_sym["VOO"]["overlaps_with"] == "SPY"
    assert "S&P 500" in by_sym["VOO"]["excluded_reason"]

    # Non-excluded winners come ahead of excluded peers.
    first_excluded = next(i for i, r in enumerate(ranked) if r["excluded"])
    assert all(not r["excluded"] for r in ranked[:first_excluded])


def test_options_mode_assesses_both_underlying_and_contract_liquidity():
    qqq = _candidate("QQQ", dollar_volume=80_000_000, spread_pct=0.01)
    qqqm = _candidate("QQQM", dollar_volume=10_000_000, spread_pct=0.03)
    thin = _candidate("THIN", dollar_volume=20_000_000, spread_pct=0.02)

    snapshots = {
        "QQQ": {"bid": 3.40, "ask": 3.44, "volume": 1200, "open_interest": 8500, "bid_size": 45, "ask_size": 50, "delayed": False},
        "QQQM": {"bid": 1.00, "ask": 1.25, "volume": 4, "open_interest": 25, "bid_size": 1, "ask_size": 1, "delayed": False},
        "THIN": {"bid": 2.00, "ask": 2.30, "volume": 2, "open_interest": 10, "bid_size": 0, "ask_size": 1, "delayed": True},
    }

    ranked = ticker_ranking.rank_instruments([qqqm, qqq, thin], options_mode=True, option_snapshots=snapshots)
    by_sym = {row["symbol"]: row for row in ranked}

    assert by_sym["QQQ"]["excluded"] is False
    assert by_sym["QQQ"]["option_liquidity"]["passed"] is True
    assert by_sym["QQQM"]["excluded"] is True
    assert by_sym["QQQM"]["option_liquidity"]["passed"] is False
    assert "contract liquidity gate failed" in by_sym["QQQM"]["excluded_reason"]
    assert by_sym["THIN"]["excluded"] is True
    assert "delayed" in by_sym["THIN"]["excluded_reason"]


def test_dynamic_return_correlation_detects_non_canonical_overlap():
    # Two synthetic non-ETF tickers with ~0.99 return correlation over 25 bars.
    base = [math.sin(i * 0.4) * 0.01 for i in range(25)]
    series = {
        "ALPH": [(i * 300_000, v) for i, v in enumerate(base)],
        "BETA": [(i * 300_000, v * 1.02 + (0.0001 if i % 2 else -0.0001)) for i, v in enumerate(base)],
        "UNRL": [(i * 300_000, math.cos(i * 0.7) * 0.01) for i in range(25)],
    }
    a = _candidate("ALPH", dollar_volume=40_000_000, spread_pct=0.02)
    b = _candidate("BETA", dollar_volume=10_000_000, spread_pct=0.06)
    u = _candidate("UNRL", dollar_volume=30_000_000, spread_pct=0.03)

    ranked = ticker_ranking.rank_instruments([a, b, u], return_series=series)
    by_sym = {row["symbol"]: row for row in ranked}

    assert by_sym["ALPH"]["excluded"] is False
    assert by_sym["UNRL"]["excluded"] is False
    assert by_sym["BETA"]["excluded"] is True
    assert by_sym["BETA"]["overlaps_with"] == "ALPH"
    assert by_sym["BETA"]["overlap_correlation"] >= 0.90
    assert "correlation" in by_sym["BETA"]["excluded_reason"]


def test_wide_spread_and_catalyst_penalties():
    clean = _candidate("MSFT", spread_pct=0.02, dollar_volume=50_000_000,
                       label={"attention": 0.9, "regime": "trend", "catalyst": False, "reason": "Clean.", "strategy": "ema_cross"})
    event = _candidate("META", spread_pct=0.03, dollar_volume=50_000_000,
                       label={"attention": 0.9, "regime": "event", "catalyst": True, "reason": "Earnings.", "strategy": "ema_cross"})
    wide = _candidate("ILLQ", spread_pct=1.25, dollar_volume=1_000_000)

    ranked = ticker_ranking.rank_instruments([wide, event, clean])
    by_sym = {row["symbol"]: row for row in ranked}

    assert by_sym["MSFT"]["composite_score"] > by_sym["META"]["composite_score"]
    assert by_sym["ILLQ"]["excluded"] is True
    assert "spread too wide" in by_sym["ILLQ"]["excluded_reason"]


def test_scanner_membership_works_for_auto_runs_blocks_overlap_and_preserves_existing_positions(temp_db, monkeypatch):
    now = datetime(2026, 12, 17, 16, 10, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now - timedelta(seconds=1)

    monkeypatch.setattr(scanner_membership, "datetime", Clock)

    # Start a deterministic unified Auto run (ai_review=False -> mode='auto') holding QQQ!
    started = pa.start_automation(temp_db, pa.AutomationStart(
        legacy_mode=True,
        book="live", symbol="QQQ", symbols=["QQQ"], selection="auto",
        horizon="intraday", interval="15m", ai_review=False,
    ))
    run_id = started["run"]["id"]

    # Opt-in approval controls: disabled until owner explicitly enables.
    with transaction(temp_db) as db:
        st0 = scanner_membership.portfolio_state(db, DEFAULT_PROFILE_ID, "live")
        assert st0["run_id"] == run_id
        assert st0["enabled"] is False
    assert scanner_membership.update(temp_db, DEFAULT_PROFILE_ID, "live", run_id, True)["enabled"] is True

    # Add QQQM and NVDA to owner's permitted watchlist universe.
    with transaction(temp_db) as db:
        db.execute(
            "INSERT INTO watchlists VALUES (?,?,?,?,?)",
            ("wl-1", DEFAULT_PROFILE_ID, "Core", None, json.dumps([{"symbol": "QQQM"}, {"symbol": "NVDA"}])),
        )
        # Also open an existing managed QQQ position to prove overlap skipping NEVER disrupts existing management.
        prof = exits.default_profile("intraday")
        es = exits.open_state(prof, "long", 500.0, 5, 4.0)
        plan = risk.build_exit_plan(500.0, stop_distance=es.initial_risk_per_unit, take_profit=es.target)
        pa._insert_position(
            db, pa._run(db, run_id), {"id": None, "symbol": "QQQ"}, code="QQQ",
            instrument="stock", venue="local", quantity=5, entry_price=500.0, plan=plan,
            sizing={}, gates={"ok": True, "reasons": []}, opened_at=now.isoformat(),
            exit_state={"horizon": "intraday", "profile": prof.to_dict(), "state": es.to_dict(), "atr": 4.0, "pending": None},
        )
        db.execute("INSERT INTO paper_positions VALUES ('live','QQQ',5,'2500')")

    def stats(db, profile, t):
        bar = (t - timedelta(minutes=5)).isoformat()
        return [
            _candidate("QQQM", score=6, dollar_volume=8_000_000, spread_pct=0.04, bar_time=bar, label=None),
            _candidate("NVDA", score=6, dollar_volume=90_000_000, spread_pct=0.01, bar_time=bar, label=None),
            _candidate("UNAUTH", score=8, dollar_volume=90_000_000, spread_pct=0.01, bar_time=bar, label=None),
        ]

    async def label(task, **args):
        tickers = [
            quick_scanner.Label(symbol=row["symbol"], attention=0.9, regime="trend", catalyst=False,
                                reason="Strong momentum and volume.", strategy="ema_cross")
            for row in args["payload"]["tickers"]
        ]
        return ai_router.AIResult(quick_scanner.Labels(tickers=tickers), "deepseek", "fixture", False, None, 0)

    monkeypatch.setattr(quick_scanner, "_statistics_for_profile", stats)
    monkeypatch.setattr(ai_router, "ask_json", label)

    # Two consecutive hits required by hysteresis.
    asyncio.run(quick_scanner.scan(temp_db, DEFAULT_PROFILE_ID, now=now))
    asyncio.run(quick_scanner.scan(temp_db, DEFAULT_PROFILE_ID, now=now + timedelta(minutes=5)))

    with transaction(temp_db) as db:
        st = scanner_membership.portfolio_state(db, DEFAULT_PROFILE_ID, "live")
        # NVDA admitted; QQQM excluded due to overlap with QQQ; UNAUTH excluded because outside permitted universe!
        assert st["managed_symbols"] == ["NVDA"]
        assert any(e["symbol"] == "QQQM" and e["overlaps_with"] == "QQQ" for e in st["exclusions"])
        assert st["changes"][0]["action"] == "added" and st["changes"][0]["symbol"] == "NVDA"
        assert st["changes"][0].get("reason")
        # Direct Tier-1 entry gate also refuses redundant QQQM entry while QQQ is open!
        refusal = pa._entry_refusal(db, "live", "QQQM")
        assert refusal is not None and "QQQ" in refusal and "Nasdaq-100" in refusal
        # Existing QQQ position remains open and fully protected!
        pos = db.execute("SELECT status, quantity FROM automation_positions WHERE run=? AND symbol='QQQ'", (run_id,)).fetchone()
        assert pos["status"] == "open" and pos["quantity"] == 5

    # Stopping QQQ on its hard stop STILL executes cleanly via monitor_exits despite QQQM skip!
    from backend.tests.test_wave2_automation import trade as insert_trade

    stop_price = 480.0
    t_exit = now + timedelta(minutes=10)
    insert_trade(temp_db, "QQQ", stop_price, t_exit)
    events = pa.monitor_exits(temp_db, now=t_exit)
    assert any(ev[1] == "stop_loss" for ev in events)


def test_quick_scanner_deduplicates_deepseek_calls_when_unchanged(temp_db, monkeypatch):
    now = datetime(2026, 12, 17, 16, 0, tzinfo=UTC)
    fixed_bar = (now - timedelta(minutes=5)).isoformat()
    calls = []

    def unchanged_stats(db, profile, t):
        return [_candidate("NVDA", score=5, bar_time=fixed_bar, label=None)]

    async def fake_label(task, **args):
        calls.append(task)
        return ai_router.AIResult(
            quick_scanner.Labels(tickers=[
                quick_scanner.Label(symbol="NVDA", attention=0.85, regime="trend", catalyst=False,
                                    reason="Strong volume.", strategy="ema_cross"),
            ]),
            "deepseek", "fixture", False, None, 0,
        )

    monkeypatch.setattr(quick_scanner, "_statistics_for_profile", unchanged_stats)
    monkeypatch.setattr(ai_router, "ask_json", fake_label)

    # First scheduled scan calls DeepSeek once.
    r1 = asyncio.run(quick_scanner.scan(temp_db, DEFAULT_PROFILE_ID, now=now))
    assert r1["status"] == "complete" and len(calls) == 1
    # Second scheduled scan 5m later with identical bar_time/score/news reuses labels -> zero extra DeepSeek calls!
    r2 = asyncio.run(quick_scanner.scan(temp_db, DEFAULT_PROFILE_ID, now=now + timedelta(minutes=5)))
    assert r2["status"] == "complete" and len(calls) == 1
    assert r2["rows"][0]["label"]["attention"] == 0.85
    # Manual scan forces refresh.
    r3 = asyncio.run(quick_scanner.scan(temp_db, DEFAULT_PROFILE_ID, manual=True, now=now + timedelta(minutes=7)))
    assert r3["status"] == "complete" and len(calls) == 2


@pytest.mark.parametrize("mixed", [False, True])
def test_live_scanner_fetches_timestamped_option_snapshots_for_options_and_mixed_runs(temp_db, monkeypatch, mixed):
    # Codex Medium #6: verify quick_scanner.scan() wires bounded, timestamped option snapshots into
    # BOTH scanner ranking and scanner_membership for options-only AND mixed runs!
    from backend import option_chain

    quick_scanner.clear_option_cache()
    now = datetime(2026, 12, 17, 16, 10, tzinfo=UTC)
    now_ms = int(now.timestamp() * 1000)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now - timedelta(seconds=1)

    monkeypatch.setattr(scanner_membership, "datetime", Clock)
    started = pa.start_automation(temp_db, pa.AutomationStart(
        legacy_mode=True,
        book="live", symbol="SPY", symbols=["SPY"], selection="auto",
        horizon="intraday", interval="15m", ai_review=True, options=True, mixed=mixed,
    ))
    run_id = started["run"]["id"]
    assert scanner_membership.update(temp_db, DEFAULT_PROFILE_ID, "live", run_id, True)["enabled"] is True

    with transaction(temp_db) as db:
        db.execute(
            "INSERT INTO watchlists VALUES (?,?,?,?,?)",
            ("wl-opt", DEFAULT_PROFILE_ID, "Opt", None, json.dumps([{"symbol": "QQQ"}, {"symbol": "QQQM"}, {"symbol": "NVDA"}])),
        )

    def stats(db, profile, t):
        bar = (t - timedelta(minutes=5)).isoformat()
        return [
            _candidate("QQQ", score=6, dollar_volume=80_000_000, spread_pct=0.01, bar_time=bar, label=None),
            _candidate("QQQM", score=6, dollar_volume=20_000_000, spread_pct=0.02, bar_time=bar, label=None),
            _candidate("NVDA", score=6, dollar_volume=90_000_000, spread_pct=0.01, bar_time=bar, label=None),
        ]

    async def fake_label(task, **args):
        tickers = [
            quick_scanner.Label(symbol=row["symbol"], attention=0.9, regime="trend", catalyst=False,
                                reason="Liquid trend setup.", strategy="ema_cross")
            for row in args["payload"]["tickers"]
        ]
        return ai_router.AIResult(quick_scanner.Labels(tickers=tickers), "deepseek", "fixture", False, None, 0)

    def fake_chain(db, symbol, count=6):
        if symbol == "QQQ":
            return {"contracts": [{
                "bid": 3.40, "ask": 3.44, "volume": 1200, "open_interest": 8500,
                "bid_size": 45, "ask_size": 50, "delayed": False, "quote_time_ms": now_ms - 2_000,
            }]}
        if symbol == "QQQM":
            return {"contracts": [{
                "bid": 1.00, "ask": 1.30, "volume": 5, "open_interest": 25,
                "bid_size": 1, "ask_size": 1, "delayed": False, "quote_time_ms": now_ms - 2_000,
            }]}
        # NVDA has stale option quote (> 30s old) -> must fail freshness gate!
        return {"contracts": [{
            "bid": 4.00, "ask": 4.05, "volume": 900, "open_interest": 5000,
            "bid_size": 30, "ask_size": 30, "delayed": False, "quote_time_ms": now_ms - 120_000,
        }]}

    monkeypatch.setattr(quick_scanner, "_statistics_for_profile", stats)
    monkeypatch.setattr(ai_router, "ask_json", fake_label)
    monkeypatch.setattr(option_chain, "chain", fake_chain)

    # Two consecutive fresh scans (hysteresis = 2).
    r1 = asyncio.run(quick_scanner.scan(temp_db, DEFAULT_PROFILE_ID, now=now))
    # Clear option cache so second scan evaluates fresh timestamps at now + 5m.
    quick_scanner.clear_option_cache()
    now2 = now + timedelta(minutes=5)
    now_ms = int(now2.timestamp() * 1000)
    r2 = asyncio.run(quick_scanner.scan(temp_db, DEFAULT_PROFILE_ID, now=now2))

    by_sym = {row["symbol"]: row for row in r2["rows"]}
    assert by_sym["QQQ"]["option_liquidity"]["passed"] is True
    assert by_sym["QQQM"]["option_liquidity"]["passed"] is False
    assert by_sym["NVDA"]["option_liquidity"]["passed"] is False
    assert any("stale" in reason for reason in by_sym["NVDA"]["option_liquidity"]["reasons"])

    with transaction(temp_db) as db:
        st = scanner_membership.portfolio_state(db, DEFAULT_PROFILE_ID, "live")
        # Only QQQ passes both underlying + fresh option contract liquidity; QQQM and stale NVDA are excluded!
        assert st["managed_symbols"] == ["QQQ"]
        excl = {e["symbol"]: e["reason"] for e in st["exclusions"]}
        assert "QQQM" in excl and "NVDA" in excl
        assert "stale" in excl["NVDA"]
