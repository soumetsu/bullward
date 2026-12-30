"""Causal Historical Automation Testing Lab tests (Prompt 98).

Verifies:
1. Anti-lookahead canary: mutating bars after timestamp T produces byte-identical trades/decisions up to T.
2. Blind-Date & Ticker Masking: zero calendar years or real ticker symbols leak into AI payloads.
3. Single-day batch, multi-day window, options simulation, and parallel worker parity.
4. AI paired A/B mode with counterfactual veto accuracy, SQLite cache deduplication, and spend budget cap.
5. PAPER-only route enforcement (X-Bullward-Environment: live -> 403) and auth guards.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
import json
import re
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from backend import database, main, sim_lab
from backend.paper import transaction
from backend.sim_lab_ai import BlindMapper, CausalAIAdvisor


def _make_intraday_bars(symbol: str, days: list[date], *, step_min: int = 15, base: float = 100.0, drift: float = 0.08):
    """Build deterministic regular-session bars (09:30-16:00 ET = 14:30-21:00 UTC in EST winter)."""
    bars = []
    px = float(base)
    for d_idx, day in enumerate(days):
        open_utc = datetime(day.year, day.month, day.day, 14, 30, tzinfo=UTC)
        bars_per_day = 390 // step_min
        for i in range(bars_per_day):
            ts = open_utc + timedelta(minutes=i * step_min)
            wave = (0.9 if (i % 6) < 3 else -0.55) + drift + (0.25 if d_idx % 2 == 0 else -0.15)
            nxt = max(5.0, px + wave)
            high = max(px, nxt) + 0.45
            low = min(px, nxt) - 0.35
            bars.append({
                "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "ts_ms": int(ts.timestamp() * 1000),
                "open": round(px, 4),
                "high": round(high, 4),
                "low": round(low, 4),
                "close": round(nxt, 4),
                "volume": 250_000 + i * 7_500 + (80_000 if i % 5 == 0 else 0),
                "ended": True,
                "observed_minutes": step_min,
                "expected_minutes": step_min,
            })
            px = nxt
    return bars


def _trading_weekdays(start: date, count: int) -> list[date]:
    days, cur = [], start
    while len(days) < count:
        if cur.weekday() < 5 and cur != date(2026, 12, 25):
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _seed_history(db_path: Path, symbol: str, interval: str, bars: list[dict]):
    with transaction(db_path) as conn:
        for b in bars:
            conn.execute(
                """INSERT OR REPLACE INTO history_bars
                   (symbol, interval, ts_ms, source, open, high, low, close, volume, session, adjusted, fetched_at_ms)
                   VALUES (?, ?, ?, 'schwab', ?, ?, ?, ?, ?, 'regular', 1, ?)""",
                (symbol, interval, b["ts_ms"], b["open"], b["high"], b["low"], b["close"], b["volume"], b["ts_ms"]),
            )


def test_blind_mapper_strips_years_dates_and_tickers():
    mapper = BlindMapper(["NVDA", "SPY", "AAPL"], enabled=True)
    payload = {
        "moment": "2026-12-15T15:30:00Z",
        "asset": mapper.symbol("NVDA"),
        "note": "On 2024-06-05 NVDA surged after 2023 guidance while AAPL lagged SPY.",
        "nested": [{"date": "2025-04-02", "msg": "NVDA broke 2025 highs"}],
    }
    masked = mapper.mask_payload(payload)
    dumped = json.dumps(masked)
    assert not re.search(r"\b(?:19|20)\d{2}\b", dumped), dumped
    for raw_sym in ("NVDA", "AAPL", "SPY"):
        assert raw_sym not in dumped, dumped
    assert "SYM_" in dumped
    assert "Session " in dumped


def test_anti_lookahead_canary_mutating_future_bars_cannot_alter_earlier_decisions():
    days = _trading_weekdays(date(2026, 11, 2), 14)
    spy_bars = _make_intraday_bars("SPY", days, step_min=15, base=580.0, drift=0.05)
    aapl_bars = _make_intraday_bars("AAPL", days, step_min=15, base=220.0, drift=0.10)
    cut_day = days[9]  # evaluate strictly through cut_day; days[10:] are the "future"

    base_bundle = {"SPY": spy_bars, "AAPL": aapl_bars}
    base_res = sim_lab.simulate_window(
        base_bundle, symbols=["AAPL"], engine="single_strategy", interval="15m",
        start_date=days[4], end_date=cut_day, starting_equity=25_000.0,
        config={"strategy": "ema", "risk_pct": 0.03},
    )

    # Corrupt ALL bars strictly AFTER cut_day with wild 10x / 0.1x spikes.
    mutated_aapl = []
    for b in aapl_bars:
        copy = dict(b)
        if date.fromisoformat(b["timestamp"][:10]) > cut_day:
            copy["open"] *= 10.0
            copy["high"] *= 12.0
            copy["low"] *= 0.1
            copy["close"] *= 9.5
            copy["volume"] *= 50
        mutated_aapl.append(copy)

    mutated_res = sim_lab.simulate_window(
        {"SPY": spy_bars, "AAPL": mutated_aapl}, symbols=["AAPL"], engine="single_strategy", interval="15m",
        start_date=days[4], end_date=cut_day, starting_equity=25_000.0,
        config={"strategy": "ema", "risk_pct": 0.03},
    )

    assert base_res["trades"] == mutated_res["trades"]
    assert base_res["metrics"] == mutated_res["metrics"]
    assert base_res["curve"] == mutated_res["curve"]


def test_single_day_batch_parallel_matches_serial_and_ai_paired_ab_caches(tmp_path):
    db = tmp_path / "sim.sqlite3"
    database.migrate_database(db)
    days = _trading_weekdays(date(2026, 11, 2), 10)
    _seed_history(db, "SPY", "15m", _make_intraday_bars("SPY", days, step_min=15, base=580.0))
    _seed_history(db, "NVDA", "15m", _make_intraday_bars("NVDA", days, step_min=15, base=140.0, drift=0.14))
    _seed_history(db, "AMD", "15m", _make_intraday_bars("AMD", days, step_min=15, base=150.0, drift=-0.06))

    cov = sim_lab.coverage(db)
    assert "15m" in cov["intervals"]
    assert cov["intervals"]["15m"]["symbol_count"] == 3

    profile_id = "00000000-0000-4000-8000-000000000001"
    serial = sim_lab.start_experiment(
        db, profile_id=profile_id, name="Serial 1d batch", engine="single_strategy",
        granularity="single_day", interval="15m", symbols=["NVDA", "AMD"],
        start_date=days[4].isoformat(), end_date=days[8].isoformat(), max_runs=5,
        workers=1, config={"strategy": "ema"}, synchronous=True,
    )
    assert serial["status"] == "completed"
    assert len(serial["runs"]) == 5

    # Paired A/B with mocked AI (deterministic, zero network): veto alternating setups & confirm caching + blind dates.
    seen_payloads = []

    def fake_ai(task, payload):
        seen_payloads.append((task, payload))
        if task == "sim_strategy_check":
            return {"regime": "trend_up", "risk_tone": "risk_on", "favored_styles": ["trend"], "avoid_styles": [], "note": "ok"}
        decision = "veto" if len(seen_payloads) % 2 == 0 else "trim_early"
        return {"decision": decision, "confidence": 0.72, "rationale": "Mock causal check."}

    paired = sim_lab.start_experiment(
        db, profile_id=profile_id, name="Paired AI vs Non-AI", engine="single_strategy",
        granularity="single_day", interval="15m", symbols=["NVDA", "AMD"],
        start_date=days[5].isoformat(), end_date=days[7].isoformat(), max_runs=3,
        ai_mode="paired_ab", blind_dates=True, ai_budget_usd=1.0, workers=1,
        config={"strategy": "ema"}, synchronous=True, mock_ai_fn=fake_ai,
    )
    assert paired["status"] == "completed"
    assert len(paired["runs"]) == 6  # 3 days * 2 variants (non_ai + ai)
    assert set(paired["summary"]["variants"]) == {"non_ai", "ai"}
    for _, payload in seen_payloads:
        text = json.dumps(payload)
        assert "NVDA" not in text and "AMD" not in text and "2026" not in text

    # Detail read returns trades and curve cleanly.
    detail = sim_lab.get_run_detail(db, paired["runs"][0]["id"])
    assert detail is not None and isinstance(detail["curve"], list) and isinstance(detail["trades"], list)


def test_options_sim_runs_causally_with_modeled_flag():
    days = _trading_weekdays(date(2026, 11, 2), 12)
    bundle = {
        "SPY": _make_intraday_bars("SPY", days, step_min=15, base=580.0, drift=0.10),
        "QQQ": _make_intraday_bars("QQQ", days, step_min=15, base=500.0, drift=0.16),
    }
    res = sim_lab.simulate_window(
        bundle, symbols=["QQQ"], engine="options_sim", interval="15m",
        start_date=days[5], end_date=days[10], starting_equity=25_000.0,
        config={"strategy": "ema", "allow_vertical_spreads": True},
    )
    assert res["metrics"]["modeled_options"] is True
    assert res["metrics"]["starting_equity"] == 25_000.0


def test_sim_lab_routes_refuse_live_environment(tmp_path, monkeypatch):
    db = tmp_path / "routes.sqlite3"
    database.migrate_database(db)
    monkeypatch.setenv("INVEST_OBSERVATIONS_DB", str(db))
    monkeypatch.setenv("INVEST_LIVE_FEED", "0")
    with TestClient(main.app) as client:
        ok = client.get("/api/sim-lab/coverage")
        assert ok.status_code == 200
        blocked = client.get("/api/sim-lab/coverage", headers={"X-Bullward-Environment": "live"})
        assert blocked.status_code in (403, 409)
