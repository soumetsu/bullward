"""Tests for the high-risk Legacy intraday & scalp multi-strategy engine (PAPER + LEGACY ONLY).

Covers:
- Strict config validation and hard bounds
- Causality / zero look-ahead across all 5 custom intraday strategies (+1 and -1 signals, time windows, conflict skip)
- Confluence risk boost and hard caps
- Mode isolation (rejected in Active, Guided, Replay, Auto-selection, AI-review, overnight, daily)
- End-to-end deterministic Tier-1 stock AND option (CALL/PUT/mixed) execution via claim_candle & venues.submit
- Scoped higher risk rails (risk_pct up to 10%, max_position_pct up to 75%, max_positions up to 15,
  max_open_stop_risk cap, daily_loss 8%/15%/25%, 1-2m cooldown, cluster_cap 4/6/8)
- Reseed suppression after pause/downtime and run_pause.start_fresh round-trip
- Strict non-interference with Active, Multi-Sleeve, and Classic Legacy caps
"""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pydantic import ValidationError

from backend import (
    automation_engine,
    decisions,
    exits,
    legacy_intraday,
    live_execution,
    main,
    news,
    option_chain,
    paper,
    paper_automation as pa,
    risk,
    run_handoff,
    run_pause,
    signal_core,
    standing,
    ticker_ranking,
    venues,
)
from backend.decisions import SnapshotRequest
from backend.observations import initialize_database, record_observation
from backend.paper import process_live_account, transaction
from backend.risk import EASTERN

ENV = {
    news.KEY_NAME: "",
    news.ENABLE_NAME: "",
    "BULLWARD_AI_SUPERVISOR": "",
    "OPENAI_API_KEY": "",
    "WEBULL_API_KEY": "",
    "WEBULL_API_SECRET": "",
    "WEBULL_PAPER_API_KEY": "",
    "WEBULL_PAPER_API_SECRET": "",
}


def _bar(et_dt: datetime, o: float, h: float, l: float, c: float, v: float = 10000.0) -> dict:
    utc_dt = et_dt.astimezone(UTC)
    return {
        "timestamp": utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "open": round(o, 4),
        "high": round(max(h, o, c), 4),
        "low": round(min(l, o, c), 4),
        "close": round(c, 4),
        "volume": float(v),
    }


def _prior_session_bars(day: datetime, count: int = 78, base: float = 100.0, step: float = 0.05) -> list[dict]:
    """Generate a full 78-bar regular 5m session (09:30-15:55 ET) on a prior trading day."""
    out = []
    t = day.replace(hour=9, minute=30, second=0, microsecond=0)
    price = base
    for _ in range(count):
        o = price
        c = price + step
        out.append(_bar(t, o, max(o, c) + 0.25, min(o, c) - 0.25, c, 10000.0))
        price = c
        t += timedelta(minutes=5)
    return out


def _open_dip_reclaim_bars(direction: int = 1) -> tuple[list[dict], str]:
    day1 = datetime(2026, 12, 14, 9, 30, tzinfo=EASTERN)
    day2 = datetime(2026, 12, 15, 9, 30, tzinfo=EASTERN)
    bars = _prior_session_bars(day1, 78, base=100.0, step=0.05 if direction > 0 else -0.05)
    last_c = bars[-1]["close"]
    if direction > 0:
        # Bar 09:30 opens near last_c (high volume sets VWAP)
        bars.append(_bar(day2, last_c + 0.5, last_c + 1.0, last_c + 0.2, last_c + 0.8, 120000.0))
        # Bar 09:35 dips sharply >0.8 ATR below VWAP and closes below VWAP
        bars.append(_bar(day2 + timedelta(minutes=5), last_c + 0.4, last_c + 0.5, last_c - 1.5, last_c - 0.3, 15000.0))
        # Bar 09:40 reclaims above VWAP on bullish candle, still above EMA50/100 anchor
        bars.append(_bar(day2 + timedelta(minutes=10), last_c + 0.1, last_c + 1.5, last_c, last_c + 1.3, 25000.0))
    else:
        bars.append(_bar(day2, last_c - 0.5, last_c - 0.2, last_c - 1.0, last_c - 0.8, 120000.0))
        bars.append(_bar(day2 + timedelta(minutes=5), last_c - 0.4, last_c + 1.5, last_c - 0.5, last_c + 0.3, 15000.0))
        bars.append(_bar(day2 + timedelta(minutes=10), last_c - 0.1, last_c, last_c - 1.5, last_c - 1.3, 25000.0))
    return bars, bars[-1]["timestamp"]


def _gap_and_go_bars(direction: int = 1) -> tuple[list[dict], str]:
    day1 = datetime(2026, 12, 14, 9, 30, tzinfo=EASTERN)
    day2 = datetime(2026, 12, 15, 9, 30, tzinfo=EASTERN)
    bars = _prior_session_bars(day1, 78, base=100.0, step=0.05 if direction > 0 else -0.05)
    prev_c = bars[-1]["close"]
    if direction > 0:
        # +1.5% gap up
        g = prev_c * 1.015
        bars.append(_bar(day2, g, g + 0.6, g - 0.2, g + 0.4, 30000.0))
        bars.append(_bar(day2 + timedelta(minutes=5), g + 0.4, g + 0.9, g + 0.2, g + 0.7, 25000.0))
        bars.append(_bar(day2 + timedelta(minutes=10), g + 0.7, g + 1.0, g + 0.4, g + 0.8, 20000.0))
        # 09:45 pullback into VWAP/EMA9 and bullish close above VWAP & EMA20
        bars.append(_bar(day2 + timedelta(minutes=15), g + 0.5, g + 1.2, g + 0.2, g + 1.1, 25000.0))
    else:
        g = prev_c * 0.985
        bars.append(_bar(day2, g, g + 0.2, g - 0.6, g - 0.4, 30000.0))
        bars.append(_bar(day2 + timedelta(minutes=5), g - 0.4, g - 0.2, g - 0.9, g - 0.7, 25000.0))
        bars.append(_bar(day2 + timedelta(minutes=10), g - 0.7, g - 0.4, g - 1.0, g - 0.8, 20000.0))
        bars.append(_bar(day2 + timedelta(minutes=15), g - 0.5, g - 0.2, g - 1.2, g - 1.1, 25000.0))
    return bars, bars[-1]["timestamp"]


def _squeeze_breakout_bars(direction: int = 1) -> tuple[list[dict], str]:
    day1 = datetime(2026, 12, 14, 9, 30, tzinfo=EASTERN)
    day2 = datetime(2026, 12, 15, 9, 30, tzinfo=EASTERN)
    # Build wide-range warmup bars on day1 (gives decent ATR ~1.0), then tight flat coil on day2 (tiny BB std!)
    bars = []
    t = day1
    p = 100.0
    for i in range(45):
        p += 0.05 if direction > 0 else -0.05
        bars.append(_bar(t, p, p + 0.9, p - 0.9, p, 10000.0))
        t += timedelta(minutes=5)
    # Day 2: 8 very tight flat bars around p from 09:30 to 10:05 so BB(20) shrinks well inside KC(1.5*ATR)
    t = day2
    for i in range(8):
        # Moderate range keeps ATR alive while closes are dead-flat (sd ~ 0.01)
        bars.append(_bar(t, p, p + 0.6, p - 0.6, p + (0.01 if i % 2 == 0 else -0.01), 10000.0))
        t += timedelta(minutes=5)
    # Add 14 more dead-flat closes so full 20-bar window has tiny stdev -> guaranteed BB inside KC for >=3 bars
    for i in range(14):
        bars.append(_bar(t, p, p + 0.5, p - 0.5, p + (0.01 if i % 2 == 0 else -0.01), 10000.0))
        t += timedelta(minutes=5)
    # Breakout bar at ~11:20 ET with strong RVOL (>=1.2x)
    if direction > 0:
        bars.append(_bar(t, p + 0.1, p + 3.0, p, p + 2.8, 30000.0))
    else:
        bars.append(_bar(t, p - 0.1, p, p - 3.0, p - 2.8, 30000.0))
    return bars, bars[-1]["timestamp"]


def _vwap_trend_pullback_bars(direction: int = 1) -> tuple[list[dict], str]:
    day1 = datetime(2026, 12, 14, 9, 30, tzinfo=EASTERN)
    day2 = datetime(2026, 12, 15, 9, 30, tzinfo=EASTERN)
    bars = _prior_session_bars(day1, 60, base=100.0, step=0.05 if direction > 0 else -0.05)
    p = bars[-1]["close"]
    t = day2
    # Steady morning trend from 09:30 to 10:15 ET
    for i in range(9):
        o = p
        c = p + (0.35 if direction > 0 else -0.35)
        bars.append(_bar(t, o, max(o, c) + 0.15, min(o, c) - 0.15, c, 15000.0))
        p = c
        t += timedelta(minutes=5)
    # Two-bar slight cooling pullback so RSI(3) drops <= 55 (or rises >= 45 for bearish)
    for _ in range(2):
        o = p
        c = p + (-0.30 if direction > 0 else 0.30)
        bars.append(_bar(t, o, max(o, c) + 0.15, min(o, c) - 0.15, c, 12000.0))
        p = c
        t += timedelta(minutes=5)
    # Bounce bar at 10:25 ET: wick touches EMA20 and closes bullish above both EMA20 & VWAP
    ctx = legacy_intraday._prepare_context(legacy_intraday._normalize_bars(bars, bars[-1]["timestamp"]))
    e20 = ctx["e20"][-1]
    vw = ctx["vwaps"][-1]
    if direction > 0:
        hi = max(vw, e20) + 0.35
        bars.append(_bar(t, e20 + 0.15, hi + 0.1, e20 - 0.05, hi, 20000.0))
    else:
        lo = min(vw, e20) - 0.35
        bars.append(_bar(t, e20 - 0.15, e20 + 0.05, lo - 0.1, lo, 20000.0))
    return bars, bars[-1]["timestamp"]


def _ibs_flush_snapback_bars(direction: int = 1) -> tuple[list[dict], str]:
    day1 = datetime(2026, 12, 14, 9, 30, tzinfo=EASTERN)
    day2 = datetime(2026, 12, 15, 9, 30, tzinfo=EASTERN)
    bars = _prior_session_bars(day1, 60, base=100.0, step=0.10 if direction > 0 else -0.10)
    p = bars[-1]["close"]
    t = day2
    # Push well away from EMA100 anchor in morning
    for _ in range(6):
        o = p
        c = p + (0.8 if direction > 0 else -0.8)
        bars.append(_bar(t, o, max(o, c) + 0.2, min(o, c) - 0.2, c, 15000.0))
        p = c
        t += timedelta(minutes=5)
    # 3 consecutive bars against the trend, ending with extreme IBS & deep RSI(2) while still on trend side of anchor
    for idx in range(3):
        o = p
        delta = -0.85 if direction > 0 else 0.85
        c = p + delta
        if direction > 0:
            bars.append(_bar(t, o, o + 0.4, c - 0.02, c, 15000.0))
        else:
            bars.append(_bar(t, o, c + 0.02, o - 0.4, c, 15000.0))
        p = c
        t += timedelta(minutes=5)
    return bars, bars[-1]["timestamp"]


class LegacyIntradayUnitTests(unittest.TestCase):
    def test_config_validation_and_bounds(self):
        default = legacy_intraday.normalize_config(None)
        self.assertEqual(default["tier"], "very_high")
        self.assertEqual(default["strategies"], list(legacy_intraday.ALL_STRATEGY_IDS))

        resolved = legacy_intraday.resolve_config({"tier": "max_risk", "strategies": ["gap_and_go", "gap_and_go"]})
        self.assertEqual(resolved.tier, "max_risk")
        self.assertEqual(resolved.strategies, ("gap_and_go",))
        self.assertEqual(resolved.risk_pct, 0.08)
        self.assertEqual(resolved.max_confluence_risk_pct, 0.10)
        self.assertEqual(resolved.max_position_pct, 0.75)
        self.assertEqual(resolved.max_positions, 15)
        self.assertEqual(resolved.max_open_stop_risk, 0.45)
        self.assertEqual(resolved.daily_loss_limit, 0.25)

        for bad in (
            {"unknown_key": 1},
            {"tier": "yolo"},
            {"strategies": []},
            {"strategies": ["not_a_strategy"]},
            {"risk_pct": 0.11},
            {"risk_pct": True},
            {"risk_pct": float("nan")},
            {"max_position_pct": 0.85},
            {"max_positions": 16},
            {"max_positions": 5.5},
            {"max_open_stop_risk": 0.55},
            {"daily_loss_limit": 0.35},
            "not_a_dict",
        ):
            with self.assertRaises(ValueError, msg=repr(bad)):
                legacy_intraday.normalize_config(bad)

    def test_warmup_guard_requires_50_bars(self):
        day1 = datetime(2026, 12, 14, 9, 30, tzinfo=EASTERN)
        bars = _prior_session_bars(day1, 30)
        res = legacy_intraday.evaluate_ensemble(bars, bars[-1]["timestamp"])
        self.assertFalse(res["ready"])
        self.assertEqual(res["signal"], 0)
        self.assertIn("30/50", res["explanation"])

    def test_all_five_strategies_fire_bullish_and_bearish_causally(self):
        cases = [
            ("open_dip_reclaim", _open_dip_reclaim_bars),
            ("gap_and_go", _gap_and_go_bars),
            ("squeeze_breakout", _squeeze_breakout_bars),
            ("vwap_trend_pullback", _vwap_trend_pullback_bars),
            ("ibs_flush_snapback", _ibs_flush_snapback_bars),
        ]
        for strat_id, builder in cases:
            for direction in (1, -1):
                with self.subTest(strategy=strat_id, direction=direction):
                    bars, candle = builder(direction)
                    cfg = {"tier": "very_high", "strategies": [strat_id]}
                    res = legacy_intraday.evaluate_ensemble(bars, candle, cfg, horizon="scalp")
                    self.assertTrue(res["ready"])
                    self.assertEqual(res["signal"], direction, msg=res)
                    self.assertEqual(res["primary_strategy"], strat_id)
                    self.assertEqual(res["fired"], [strat_id])
                    self.assertEqual(res["confluence"], 1)
                    self.assertEqual(res["risk_pct"], 0.05)
                    prof = exits.ExitProfile.from_dict(res["exit_profile"])
                    self.assertEqual(prof.flatten, "session_close")
                    self.assertFalse(prof.signal_reversal)
                    self.assertGreater(prof.stop_atr, 0)

                    # Strict causality / zero look-ahead: appending wildly opposite future bars must not change result
                    last_dt = datetime.fromisoformat(candle.replace("Z", "+00:00")).astimezone(EASTERN)
                    future = [
                        _bar(last_dt + timedelta(minutes=5), 500.0, 600.0, 400.0, 550.0, 9_000_000.0),
                        _bar(last_dt + timedelta(minutes=10), 10.0, 12.0, 5.0, 6.0, 9_000_000.0),
                    ]
                    res_future = legacy_intraday.evaluate_ensemble(bars + future, candle, cfg, horizon="scalp")
                    self.assertEqual(res_future, res)

    def test_confluence_boost_and_conflict_skip(self):
        bars, candle = _open_dip_reclaim_bars(1)
        # Force two strategies to agree via stubbed evaluators to test confluence boost + cap cleanly
        with patch.dict(legacy_intraday._EVALUATORS, {
            "open_dip_reclaim": lambda b, c: (1, 0.85, "bull 1"),
            "gap_and_go": lambda b, c: (1, 0.75, "bull 2"),
        }):
            res = legacy_intraday.evaluate_ensemble(
                bars, candle, {"tier": "max_risk", "strategies": ["open_dip_reclaim", "gap_and_go"]},
            )
            self.assertEqual(res["signal"], 1)
            self.assertEqual(res["confluence"], 2)
            self.assertEqual(res["fired"], ["open_dip_reclaim", "gap_and_go"])
            self.assertEqual(res["risk_pct"], 0.10)  # 8% * 1.25 = 10% (clamped to MAX_RISK_PCT)

        with patch.dict(legacy_intraday._EVALUATORS, {
            "open_dip_reclaim": lambda b, c: (1, 0.85, "bull"),
            "gap_and_go": lambda b, c: (-1, 0.80, "bear"),
        }):
            res = legacy_intraday.evaluate_ensemble(
                bars, candle, {"tier": "very_high", "strategies": ["open_dip_reclaim", "gap_and_go"]},
            )
            self.assertEqual(res["signal"], 0)
            self.assertEqual(res["fired"], [])
            self.assertIn("Conflicting", res["explanation"])

    def test_live_activation_locks_remain_disabled(self):
        self.assertFalse(live_execution.LIVE_EXECUTION_ACTIVATION_ALLOWED)
        self.assertFalse(live_execution.LIVE_AUTOMATION_ACTIVATION_ALLOWED)

    def test_incomplete_bucket_zero_volume_truncated_gap_and_ibs_single_pulse(self):
        # 1. Incomplete decision bucket (1/5 observed minutes) MUST be skipped; 80%+ quiet-minute coverage (4/5, 12/15) passes
        bars, candle = _open_dip_reclaim_bars(1)
        bars[-1] = dict(bars[-1], observed_minutes=1, expected_minutes=5)
        res_inc = legacy_intraday.evaluate_ensemble(
            bars, candle, {"tier": "very_high", "strategies": ["open_dip_reclaim"]}, horizon="scalp", interval="5m",
        )
        self.assertFalse(res_inc["ready"])
        self.assertEqual(res_inc["signal"], 0)
        self.assertIn("incomplete minute coverage", res_inc["explanation"])

        self.assertTrue(legacy_intraday._bar_has_coverage(4, 5))
        self.assertFalse(legacy_intraday._bar_has_coverage(3, 5))
        self.assertTrue(legacy_intraday._bar_has_coverage(12, 15))
        self.assertTrue(legacy_intraday._bar_has_coverage(14, 15))
        self.assertFalse(legacy_intraday._bar_has_coverage(11, 15))
        self.assertTrue(legacy_intraday._bar_has_coverage(1, 1))
        self.assertFalse(legacy_intraday._bar_has_coverage(0, 1))

        bars_quiet, candle_quiet = _open_dip_reclaim_bars(1)
        bars_quiet[-1] = dict(bars_quiet[-1], observed_minutes=4, expected_minutes=5)
        res_quiet = legacy_intraday.evaluate_ensemble(
            bars_quiet, candle_quiet, {"tier": "very_high", "strategies": ["open_dip_reclaim"]}, horizon="scalp", interval="5m",
        )
        self.assertTrue(res_quiet["ready"])
        self.assertEqual(res_quiet["signal"], 1)

        # Outside playbook entry window (e.g. 15:15 ET) explains the active window clearly
        late_bars = [
            _bar(datetime(2026, 12, 14, 9, 30, tzinfo=EASTERN) + timedelta(minutes=5 * i), 100.0, 100.5, 99.5, 100.0)
            for i in range(55)
        ] + [
            _bar(datetime(2026, 12, 15, 9, 30, tzinfo=EASTERN) + timedelta(minutes=5 * i), 100.0, 100.5, 99.5, 100.0)
            for i in range(70)
        ]
        res_late = legacy_intraday.evaluate_ensemble(
            late_bars, late_bars[-1]["timestamp"], {"tier": "max_risk"}, horizon="scalp", interval="5m",
        )
        self.assertTrue(res_late["ready"])
        self.assertEqual(res_late["signal"], 0)
        self.assertIn("Outside active playbook entry windows", res_late["explanation"])

        # 2. Zero/missing volume produces vwap=None & rvol=None and does not trigger VWAP or squeeze strategies
        bars_zv, candle_zv = _open_dip_reclaim_bars(1)
        for b in bars_zv:
            b["volume"] = 0.0
        res_zv = legacy_intraday.evaluate_ensemble(
            bars_zv, candle_zv, {"tier": "very_high", "strategies": ["open_dip_reclaim"]}, horizon="scalp", interval="5m",
        )
        self.assertEqual(res_zv["signal"], 0)
        self.assertIsNone(res_zv["vwap"])
        self.assertIsNone(res_zv["rvol"])

        # 3. Truncated prior session (ending at 14:25 ET, not 15:55 ET) must NOT anchor gap_and_go
        day1 = datetime(2026, 12, 14, 9, 30, tzinfo=EASTERN)
        day2 = datetime(2026, 12, 15, 9, 30, tzinfo=EASTERN)
        trunc_bars = _prior_session_bars(day1, 60, base=100.0, step=0.05)  # stops 14:25 ET!
        g = trunc_bars[-1]["close"] * 1.015
        trunc_bars.append(_bar(day2, g, g + 0.6, g - 0.2, g + 0.4, 30000.0))
        trunc_bars.append(_bar(day2 + timedelta(minutes=5), g + 0.4, g + 0.9, g + 0.2, g + 0.7, 25000.0))
        trunc_bars.append(_bar(day2 + timedelta(minutes=10), g + 0.7, g + 1.0, g + 0.4, g + 0.8, 20000.0))
        trunc_bars.append(_bar(day2 + timedelta(minutes=15), g + 0.5, g + 1.2, g + 0.2, g + 1.1, 25000.0))
        res_trunc = legacy_intraday.evaluate_ensemble(
            trunc_bars, trunc_bars[-1]["timestamp"], {"tier": "very_high", "strategies": ["gap_and_go"]}, interval="5m",
        )
        self.assertEqual(res_trunc["signal"], 0)

        # 4. IBS flush snapback emits a single pulse (+1 on bar 3, 0 on bar 4 of the same flush!)
        bars_ibs, candle3 = _ibs_flush_snapback_bars(1)
        res3 = legacy_intraday.evaluate_ensemble(
            bars_ibs, candle3, {"tier": "very_high", "strategies": ["ibs_flush_snapback"]}, interval="5m",
        )
        self.assertEqual(res3["signal"], 1)
        t4 = datetime.fromisoformat(candle3.replace("Z", "+00:00")).astimezone(EASTERN) + timedelta(minutes=5)
        prev_c = bars_ibs[-1]["close"]
        bar4 = _bar(t4, prev_c, prev_c + 0.2, prev_c - 0.82, prev_c - 0.80, 15000.0)
        res4 = legacy_intraday.evaluate_ensemble(
            bars_ibs + [bar4], bar4["timestamp"], {"tier": "very_high", "strategies": ["ibs_flush_snapback"]}, interval="5m",
        )
        self.assertEqual(res4["signal"], 0)

        # 5. Squeeze breakout requires strictly prior complete bars to arm (and rejects partial same-session history)
        sq_bars, sq_candle = _squeeze_breakout_bars(1)
        res_sq = legacy_intraday.evaluate_ensemble(
            sq_bars, sq_candle, {"tier": "very_high", "strategies": ["squeeze_breakout"]}, interval="5m",
        )
        self.assertEqual(res_sq["signal"], 1)

        sq_partial = [
            dict(b, observed_minutes=1, expected_minutes=5)
            if b["timestamp"].startswith("2026-12-15") and b["timestamp"] != sq_candle else b
            for b in sq_bars
        ]
        res_sq_partial = legacy_intraday.evaluate_ensemble(
            sq_partial, sq_candle, {"tier": "very_high", "strategies": ["squeeze_breakout"]}, interval="5m",
        )
        self.assertFalse(res_sq_partial["ready"])
        self.assertEqual(res_sq_partial["signal"], 0)

        # Omitting an entire 5m bucket from the current session MUST also be rejected!
        sq_omitted = [b for b in sq_bars if b["timestamp"] != "2026-12-15T15:00:00Z"]
        self.assertEqual(len(sq_omitted), len(sq_bars) - 1)
        res_sq_omitted = legacy_intraday.evaluate_ensemble(
            sq_omitted, sq_candle, {"tier": "very_high", "strategies": ["squeeze_breakout"]}, interval="5m",
        )
        self.assertFalse(res_sq_omitted["ready"])
        self.assertEqual(res_sq_omitted["signal"], 0)
        self.assertIn("missing candle buckets", res_sq_omitted["explanation"])

        # 6. Missing intermediate trading day (Friday -> Tuesday with Monday absent) MUST NOT anchor gap_and_go!
        fri = datetime(2026, 12, 11, 9, 30, tzinfo=EASTERN)
        tue = datetime(2026, 12, 15, 9, 30, tzinfo=EASTERN)  # Monday Dec 14 is a regular session, omitted here
        skip_mon_bars = _prior_session_bars(fri, 78, base=100.0, step=0.05)
        g = skip_mon_bars[-1]["close"] * 1.015
        skip_mon_bars.append(_bar(tue, g, g + 0.6, g - 0.2, g + 0.4, 30000.0))
        skip_mon_bars.append(_bar(tue + timedelta(minutes=5), g + 0.4, g + 0.9, g + 0.2, g + 0.7, 25000.0))
        skip_mon_bars.append(_bar(tue + timedelta(minutes=10), g + 0.7, g + 1.0, g + 0.4, g + 0.8, 20000.0))
        skip_mon_bars.append(_bar(tue + timedelta(minutes=15), g + 0.5, g + 1.2, g + 0.2, g + 1.1, 25000.0))
        res_skip_mon = legacy_intraday.evaluate_ensemble(
            skip_mon_bars, skip_mon_bars[-1]["timestamp"], {"tier": "very_high", "strategies": ["gap_and_go"]}, interval="5m",
        )
        self.assertEqual(res_skip_mon["signal"], 0)


class LegacyIntradayIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory(dir=Path.cwd())
        self.db = Path(self.directory.name) / "legacy_intraday.sqlite3"
        initialize_database(self.db)
        self.env = patch.dict(os.environ, ENV)
        self.env.start()
        news.clear_cache()
        pa._option_polled.clear()
        self.now = datetime(2026, 12, 15, 14, 46, tzinfo=UTC)  # 09:46 ET (1 min after 09:40-09:45 5m bar ends)

        class FixedClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return self.now if tz is None or tz is UTC else self.now.astimezone(tz)

        self.clocks = [
            patch.object(mod, "datetime", FixedClock)
            for mod in (pa, decisions, paper, standing, option_chain, venues)
        ] + [patch.object(option_chain.time, "time", side_effect=lambda: self.now.timestamp())]
        for c in self.clocks:
            c.start()

    def tearDown(self):
        for c in self.clocks:
            c.stop()
        news.close()
        self.env.stop()
        self.directory.cleanup()

    def _rows(self, sql, *args):
        with closing(sqlite3.connect(self.db)) as c:
            c.row_factory = sqlite3.Row
            return [dict(r) for r in c.execute(sql, args)]

    def _seed_bars_and_quote(self, symbol: str, bars: list[dict], quote_at: datetime):
        with transaction(self.db) as c:
            for b in bars:
                # Expand each 5m bar into 5 completed 1m webull_bars so decisions/create_snapshot aggregates exact OHLCV
                start = datetime.fromisoformat(b["timestamp"].replace("Z", "+00:00"))
                vol_part = b["volume"] / 5.0
                for m in range(5):
                    mt = start + timedelta(minutes=m)
                    o = b["open"] if m == 0 else b["close"]
                    h = b["high"] if m == 1 else max(o, b["close"])
                    l = b["low"] if m == 2 else min(o, b["close"])
                    cl = b["close"]
                    c.execute(
                        """INSERT OR REPLACE INTO webull_bars
                           (symbol, minute, session, acquired, origin, open, high, low, close, volume)
                           VALUES (?, ?, 'RTH', ?, 'test', ?, ?, ?, ?, ?)""",
                        (symbol, mt.strftime("%Y-%m-%dT%H:%M:%SZ"), (mt + timedelta(minutes=1)).isoformat(),
                         o, h, l, cl, vol_part),
                    )
        last_price = bars[-1]["close"]
        ms = int(quote_at.timestamp() * 1000)
        msg = {
            "id": symbol, "price": last_price, "time": ms, "kind": "stock_snapshot",
            "bid": round(last_price - 0.01, 4), "ask": round(last_price + 0.01, 4),
            "bid_size": 500, "ask_size": 500, "last": last_price,
            "quote_time_ms": ms, "recv_ts_ms": ms,
        }
        record_observation(self.db, msg, quote_at)

    def _start_hr(self, **kwargs):
        base = dict(
            book="live", symbol="AAPL", symbols=["AAPL"], interval="5m",
            strategy=pa.HIGH_RISK_INTRADAY_STRATEGY, automation_mode="legacy", legacy_mode=True,
            params={"tier": "max_risk", "strategies": list(legacy_intraday.ALL_STRATEGY_IDS)},
        )
        base.update(kwargs)
        return pa.start_automation(self.db, pa.AutomationStart(**base))

    def test_mode_isolation_and_options_endpoint(self):
        opts = pa.strategy_options()
        self.assertIn("high_risk_intraday", opts)
        self.assertEqual(opts["high_risk_intraday"]["strategy"], pa.HIGH_RISK_INTRADAY_STRATEGY)
        self.assertEqual(len(opts["high_risk_intraday"]["tiers"]), 3)
        self.assertEqual(len(opts["high_risk_intraday"]["strategies"]), len(legacy_intraday.ALL_STRATEGY_IDS))
        self.assertEqual(main.API_REVISION, 102)

        # Rejected in Active, Guided, auto selection, AI review, overnight, daily, mismatched horizon
        reject_cases = [
            dict(automation_mode="active", legacy_mode=False),
            dict(automation_mode="guided", legacy_mode=False),
            dict(automation_mode=None, legacy_mode=False),  # defaults to active -> rejected
            dict(ai_review=True),
            dict(supervisor=True),
            dict(allow_overnight=True),
            dict(interval="1d"),
            dict(interval="5m", horizon="intraday"),
            dict(interval="15m", horizon="scalp"),
            dict(scanner=True),
        ]
        for bad in reject_cases:
            with self.subTest(bad=bad):
                with self.assertRaises((ValueError, ValidationError)):
                    self._start_hr(**bad)

    def test_deterministic_stock_entry_higher_caps_reseed_and_exit_profile(self):
        bars, candle = _open_dip_reclaim_bars(1)
        # Start run BEFORE the 09:40-09:45 ET candle ends (09:45 ET = 14:45 UTC)
        self.now = datetime(2026, 12, 15, 14, 32, tzinfo=UTC)
        state = self._start_hr(params={"tier": "max_risk", "strategies": ["open_dip_reclaim"]})
        run_id = state["run"]["id"]
        self.assertEqual(state["run"]["strategy"], pa.HIGH_RISK_INTRADAY_STRATEGY)
        self.assertEqual(state["run"]["horizon"], "scalp")
        self.assertFalse(state["run"]["allow_overnight"])
        self.assertEqual(state["high_risk_intraday"]["tier"], "max_risk")

        # Seed $10,000 paper cash so risk sizing & notional checks have clear numbers
        with transaction(self.db) as c:
            c.execute("UPDATE paper_accounts SET cash='10000' WHERE id='live'")

        # EntryEngine skips Tier-2 selection for high-risk intraday
        engine = automation_engine.EntryEngine(self.db)
        self.assertEqual(engine.selection_due(self.now), [])

        # Advance clock to 09:46 ET (14:46 UTC) after 09:40-09:45 bar closes
        self.now = datetime(2026, 12, 15, 14, 46, tzinfo=UTC)
        self._seed_bars_and_quote("AAPL", bars, self.now)

        # First verify reseed suppression after pause/downtime using the real run_pause._reseed helper
        with transaction(self.db) as c:
            run_pause._reseed(c, run_id, ["AAPL"])
        req = SnapshotRequest(symbol="AAPL", interval="5m", timestamp=datetime.fromisoformat(candle.replace("Z", "+00:00")),
                              short=2, long=3, book="live")
        res_reseed = pa.claim_candle(self.db, run_id, req, "Webull")
        self.assertEqual(res_reseed["status"], "no_order")
        self.assertEqual(len(self._rows("SELECT * FROM paper_orders WHERE account_id='live'")), 0)

        # Clear that job and run fresh (non-reseed) claim -> must create risk-sized stock BUY order > 20% notional!
        with transaction(self.db) as c:
            c.execute("DELETE FROM paper_automation_jobs WHERE run_id=?", (run_id,))
            c.execute("DELETE FROM automation_signals WHERE run=?", (run_id,))
        res = pa.claim_candle(self.db, run_id, req, "Webull")
        self.assertEqual(res["status"], "pending", msg=res)
        orders = self._rows("SELECT * FROM paper_orders WHERE account_id='live'")
        self.assertEqual(len(orders), 1)
        qty = int(orders[0]["quantity"])
        notional = qty * bars[-1]["close"]
        # Standard portfolio has $10,000 cash; max_risk allows up to 75% notional ($7,500), well above standard 20% ($2,000)!
        self.assertGreater(notional, 2500.0)
        self.assertLessEqual(notional, 7500.0)

        positions = self._rows("SELECT * FROM automation_positions WHERE run=?", run_id)
        self.assertEqual(len(positions), 1)
        exit_state = json.loads(positions[0]["exit_state"])
        self.assertEqual(exit_state["profile"]["flatten"], "session_close")
        self.assertFalse(exit_state["profile"]["signal_reversal"])
        self.assertAlmostEqual(exit_state["profile"]["stop_atr"], round(2.5 * 1.05, 3))

        # Fill on next tick; verify process_live_account succeeds under max_risk 75% notional cap
        self.now = datetime(2026, 12, 15, 14, 46, 5, tzinfo=UTC)
        self._seed_bars_and_quote("AAPL", bars, self.now)
        process_live_account(self.db)
        filled = self._rows("SELECT status FROM paper_orders WHERE id=?", orders[0]["id"])[0]["status"]
        self.assertEqual(filled, "filled")

        # Verify run_handoff & start_fresh round-trip after pause
        with transaction(self.db) as c:
            saved_handoff = run_handoff.settings(c, "live")
            self.assertEqual(saved_handoff["strategy"], pa.HIGH_RISK_INTRADAY_STRATEGY)
            self.assertEqual(saved_handoff["params"]["tier"], "max_risk")
        run_pause.pause(self.db, run_id, actor="owner", kind="pause", now=self.now, reason="test pause")
        fresh = run_pause.start_fresh(self.db, run_id, webull_paper=False)
        self.assertEqual(fresh["run"]["strategy"], pa.HIGH_RISK_INTRADAY_STRATEGY)
        self.assertEqual(fresh["high_risk_intraday"]["tier"], "max_risk")
        self.assertTrue(fresh["run"]["enabled"])

    def test_deterministic_options_call_and_put_and_mixed_fallback(self):
        # Mock option chain with fresh passing CALL and PUT quotes
        expiry = "2026-12-18"
        now_ms = int(datetime(2026, 12, 15, 14, 46, tzinfo=UTC).timestamp() * 1000)

        def fake_chain(db, symbol, expiry=None, count=5):
            spot = 103.5
            return {
                "symbol": symbol, "spot": spot, "spot_time": now_ms,
                "expiry": "2026-12-18", "dates": ["2026-12-18"],
                "contracts": [
                    {
                        "symbol": "AAPL261218C00105000", "underlying": "AAPL", "kind": "CALL",
                        "strike": 105.0, "expiry": "2026-12-18", "bid": 2.00, "ask": 2.04,
                        "bid_size": 50, "ask_size": 50, "volume": 1000, "open_interest": 5000,
                        "delta": 0.50, "last": 2.02, "time": now_ms, "quote_time_ms": now_ms, "recv_ts_ms": now_ms,
                    },
                    {
                        "symbol": "AAPL261218P00100000", "underlying": "AAPL", "kind": "PUT",
                        "strike": 100.0, "expiry": "2026-12-18", "bid": 2.00, "ask": 2.04,
                        "bid_size": 50, "ask_size": 50, "volume": 1000, "open_interest": 5000,
                        "delta": -0.50, "last": 2.02, "time": now_ms, "quote_time_ms": now_ms, "recv_ts_ms": now_ms,
                    },
                ],
            }

        # 1. Bearish signal (-1) in options-only mode must buy PUT deterministically (no AI review!)
        bars_dn, candle_dn = _open_dip_reclaim_bars(-1)
        self.now = datetime(2026, 12, 15, 14, 32, tzinfo=UTC)
        state = self._start_hr(options=True, params={"tier": "very_high", "strategies": ["open_dip_reclaim"]})
        run_id = state["run"]["id"]
        with transaction(self.db) as c:
            c.execute("UPDATE paper_accounts SET cash='10000' WHERE id='live'")
        self.now = datetime(2026, 12, 15, 14, 46, tzinfo=UTC)
        self._seed_bars_and_quote("AAPL", bars_dn, self.now)
        req_dn = SnapshotRequest(symbol="AAPL", interval="5m",
                                 timestamp=datetime.fromisoformat(candle_dn.replace("Z", "+00:00")),
                                 short=2, long=3, book="live")
        with patch.object(option_chain, "chain", side_effect=fake_chain), \
             patch.object(option_chain, "listed", return_value=fake_chain(None, "AAPL")["contracts"]), \
             patch.object(option_chain, "quotes", return_value={"AAPL261218P00100000": fake_chain(None, "AAPL")["contracts"][1]}):
            res_put = pa.claim_candle(self.db, run_id, req_dn, "Webull")
        self.assertEqual(res_put["status"], "filled", msg=res_put)
        contracts = self._rows("SELECT * FROM contracts WHERE book='live' AND qty > 0")
        self.assertEqual(len(contracts), 1)
        self.assertEqual(contracts[0]["code"], "AAPL261218P00100000")
        opt_pos = self._rows("SELECT * FROM automation_positions WHERE run=?", run_id)
        self.assertEqual(len(opt_pos), 1)
        self.assertEqual(opt_pos[0]["instrument"], "option")
        self.assertIsNotNone(json.loads(opt_pos[0]["exit_plan"])["stop_loss"])

        # 2. Mixed mode: when no option contract passes gates, bullish signal falls back cleanly to stock BUY
        pa.stop_automation(self.db, run_id)
        with transaction(self.db) as c:
            c.execute("DELETE FROM contracts WHERE book='live'")
            c.execute("DELETE FROM automation_positions WHERE book='live'")
            c.execute("DELETE FROM paper_automation_jobs WHERE book='live'")
        bars_up, candle_up = _open_dip_reclaim_bars(1)
        self.now = datetime(2026, 12, 15, 14, 32, tzinfo=UTC)
        state_mix = self._start_hr(options=True, mixed=True,
                                   params={"tier": "high", "strategies": ["open_dip_reclaim"]})
        self.now = datetime(2026, 12, 15, 14, 46, tzinfo=UTC)
        self._seed_bars_and_quote("AAPL", bars_up, self.now)
        req_up = SnapshotRequest(symbol="AAPL", interval="5m",
                                 timestamp=datetime.fromisoformat(candle_up.replace("Z", "+00:00")),
                                 short=2, long=3, book="live")
        empty_chain = {"symbol": "AAPL", "spot": 103.5, "spot_time": now_ms, "expiry": expiry, "dates": [expiry], "contracts": []}
        with patch.object(option_chain, "chain", return_value=empty_chain):
            res_mix = pa.claim_candle(self.db, state_mix["run"]["id"], req_up, "Webull")
        self.assertEqual(res_mix["status"], "pending", msg=res_mix)
        self.assertEqual(len(self._rows("SELECT * FROM paper_orders WHERE account_id='live' AND status='pending'")), 1)

    def test_scoped_risk_caps_daily_loss_cooldown_cluster_and_strict_isolation(self):
        # 1. Start high tier (8% daily loss, 8 max positions, 35% max pos, 18% stop-risk cap, 2m cooldown, 4 cluster cap)
        self.now = datetime(2026, 12, 15, 14, 32, tzinfo=UTC)
        state = self._start_hr(params={"tier": "high", "strategies": ["open_dip_reclaim"]})
        run_id = state["run"]["id"]
        with transaction(self.db) as c:
            self.assertEqual(pa._position_limit(c, "live"), 8)
            self.assertEqual(pa._effective_max_position_pct(c, "live"), Decimal("0.35"))

            # Shorter 2-minute cooldown: exit at 14:40, 5m bar 14:40-14:45 -> allowed (5m >= 2m and started >= exited)!
            # Exit at 14:43, 1m bar 14:43-14:44 -> refused (1m < 2m)!
            c.execute(
                """INSERT INTO automation_positions
                   (id, run, book, symbol, code, instrument, venue, quantity, entry_price, exit_plan,
                    sizing, gates, created_at, opened_at, closed_at, status)
                   VALUES ('p1', ?, 'live', 'AAPL', 'AAPL', 'stock', 'local', 1, '100', ?, '{}', '{}',
                           ?, ?, ?, 'closed')""",
                (run_id, json.dumps(risk.build_exit_plan(100, stop_distance=2).to_dict()),
                 "2026-12-15T14:35:00+00:00", "2026-12-15T14:35:00+00:00", "2026-12-15T14:43:00+00:00"),
            )
            short_job = {"candle": "2026-12-15T14:43:00Z", "cutoff": "2026-12-15T14:44:00+00:00", "interval": "1m"}
            ok_job = {"candle": "2026-12-15T14:44:00Z", "cutoff": "2026-12-15T14:45:00+00:00", "interval": "1m"}
            self.assertIsNotNone(pa._cooldown_refusal(c, "live", "AAPL", short_job))
            self.assertIsNone(pa._cooldown_refusal(c, "live", "AAPL", ok_job))

            # Daily loss limit: high tier = 8% (from $10,000 baseline: allows 5% drawdown, trips at 8.5%)
            c.execute("UPDATE paper_accounts SET cash='10000' WHERE id='live'")
            standing._ensure_day(c, "live", self.now)
            run_row = pa._run(c, run_id)
            c.execute("UPDATE paper_accounts SET cash='9500' WHERE id='live'")
            self.assertIsNone(standing.observe(c, run_row, self.now))
            c.execute("UPDATE paper_accounts SET cash='9150' WHERE id='live'")
            self.assertEqual(standing.observe(c, run_row, self.now), standing.LIMIT_REASON)

            # Open stop-risk cap enforcement (high tier = 18% of $9,150 = $1,647)
            self.assertIsNotNone(
                pa._position_size_refusal(c, "live", Decimal("100"), 1, extra_stop_risk=1700.0)
            )
            self.assertIsNone(
                pa._position_size_refusal(c, "live", Decimal("100"), 1, extra_stop_risk=500.0)
            )

        # 2. Stop high-risk run -> portfolio MUST immediately revert to standard strict caps!
        pa.stop_automation(self.db, run_id)
        with transaction(self.db) as c:
            self.assertEqual(pa._position_limit(c, "live"), 5)
            self.assertEqual(pa._effective_max_position_pct(c, "live"), Decimal("0.20"))
            # Same 2m-after-exit bar is now refused under standard 5m REENTRY_COOLDOWN!
            self.assertIsNotNone(pa._cooldown_refusal(c, "live", "AAPL", ok_job))

        # 3. Standard signal_core.stock_sizing still rejects risk_pct > 0.05!
        bars, candle = _open_dip_reclaim_bars(1)
        with self.assertRaises(ValueError):
            signal_core.stock_sizing(
                bars=bars, candle=candle, close=100.0, equity=Decimal("10000"), cash=Decimal("10000"),
                settings={"risk_pct": 0.08, "max_position_pct": 0.50},
            )
        # Standard ticker_ranking.cluster_refusal still enforces MAX_PER_CLUSTER = 2!
        returns = {sym: {f"2026-01-{d:02d}": 0.01 * ((d % 5) - 2) for d in range(1, 32)} for sym in ("NVDA", "AMD", "AVGO")}
        # Expand to >= 60 points for dynamic correlation
        returns = {sym: {f"d{d}": 0.01 * ((d % 7) - 3) for d in range(70)} for sym in ("NVDA", "AMD", "AVGO")}
        self.assertIsNotNone(ticker_ranking.cluster_refusal("AVGO", ["NVDA", "AMD"], returns))
        self.assertIsNone(ticker_ranking.cluster_refusal("AVGO", ["NVDA", "AMD"], returns, max_per_cluster=4))

        # 4. Classic Legacy options without AI review is STILL rejected!
        with self.assertRaises(ValueError):
            pa.start_automation(self.db, pa.AutomationStart(
                book="live", symbol="AAPL", mode="sma", options=True, legacy_mode=True,
            ))

    def test_current_equity_risk_enforcement_and_fill_revalidation(self):
        # 1. Stock sizing at admission must use CURRENT equity ($8,000), not stale frozen snapshot equity ($10,000).
        bars, candle = _open_dip_reclaim_bars(1)
        self.now = datetime(2026, 12, 15, 14, 32, tzinfo=UTC)
        state = self._start_hr(params={"tier": "max_risk", "strategies": ["open_dip_reclaim"]})
        run_id = state["run"]["id"]
        with transaction(self.db) as c:
            c.execute("UPDATE paper_accounts SET cash='10000' WHERE id='live'")
        self.now = datetime(2026, 12, 15, 14, 46, tzinfo=UTC)
        self._seed_bars_and_quote("AAPL", bars, self.now)

        req = SnapshotRequest(symbol="AAPL", interval="5m",
                              timestamp=datetime.fromisoformat(candle.replace("Z", "+00:00")),
                              short=2, long=3, book="live")
        snap = decisions.create_snapshot(self.db, req, "Webull", strategy="sma", live_claim=True)
        with transaction(self.db) as c:
            cfg = pa._settings(c, run_id)
        pa._enrich(self.db, snap, cfg, mode="sma", options=False, level="balanced", previous=None,
                   basis={"equity": "10000", "cash": "10000", "held": {}, "source": "Local marks"}, live=True)
        sym_cfg = pa._entry_cfg(cfg, snap["facts"])
        # Drop live equity from $10,000 to $8,000 before admission!
        with transaction(self.db) as c:
            c.execute("UPDATE paper_accounts SET cash='8000' WHERE id='live'")
            qty, entry = pa._live_stock_entry(c, "AAPL", snap, sym_cfg, "balanced")
        self.assertGreater(qty, 0)
        stop_dist = entry["sizing"]["stop_distance"]
        # 8% of $8,000 = $640 max stop risk (NOT $800 from stale $10,000 basis!)
        self.assertLessEqual(qty * stop_dist, 8000.0 * 0.08 + 1e-6)

        # 2. Pending local stock fill revalidates Level 1 quote (bad/wide spread on next tick rejects fill!)
        with transaction(self.db) as c:
            c.execute("UPDATE paper_accounts SET cash='10000' WHERE id='live'")
        res = pa.claim_candle(self.db, run_id, req, "Webull")
        self.assertEqual(res["status"], "pending", msg=res)
        order_id = self._rows("SELECT id FROM paper_orders WHERE account_id='live'")[0]["id"]
        # Next tick carries an unacceptably wide spread (bid=90, ask=120 -> fails Level 1 gate)
        self.now = datetime(2026, 12, 15, 14, 46, 5, tzinfo=UTC)
        ms = int(self.now.timestamp() * 1000)
        bad_msg = {
            "id": "AAPL", "price": 105.0, "time": ms, "kind": "stock_snapshot",
            "bid": 90.0, "ask": 120.0, "bid_size": 10, "ask_size": 10,
            "last": 105.0, "quote_time_ms": ms, "recv_ts_ms": ms,
        }
        record_observation(self.db, bad_msg, self.now)
        process_live_account(self.db)
        order_row = self._rows("SELECT status, reason FROM paper_orders WHERE id=?", order_id)[0]
        self.assertEqual(order_row["status"], "rejected")
        self.assertIn("Level 1 quote gate", order_row["reason"])

        # 3. Pending local stock fill also rejects if equity drops below per-trade risk before fill
        with transaction(self.db) as c:
            c.execute("DELETE FROM paper_automation_jobs WHERE run_id=?", (run_id,))
            c.execute("DELETE FROM paper_orders WHERE account_id='live'")
            c.execute("DELETE FROM automation_positions WHERE run=?", (run_id,))
            c.execute("UPDATE paper_accounts SET cash='10000' WHERE id='live'")
        self.now = datetime(2026, 12, 15, 14, 46, 10, tzinfo=UTC)
        self._seed_bars_and_quote("AAPL", bars, self.now)
        res2 = pa.claim_candle(self.db, run_id, req, "Webull")
        self.assertEqual(res2["status"], "pending", msg=res2)
        order_id2 = self._rows("SELECT id FROM paper_orders WHERE account_id='live'")[0]["id"]
        with transaction(self.db) as c:
            # Drop cash drastically so reserved order's stop risk exceeds 8% of current equity
            c.execute("UPDATE paper_accounts SET cash='3000' WHERE id='live'")
        self.now = datetime(2026, 12, 15, 14, 46, 15, tzinfo=UTC)
        self._seed_bars_and_quote("AAPL", bars, self.now)
        process_live_account(self.db)
        order_row2 = self._rows("SELECT status, reason FROM paper_orders WHERE id=?", order_id2)[0]
        self.assertEqual(order_row2["status"], "rejected")

    def test_call_and_0dte_options_and_intraday_no_signal_reversal_and_start_fresh_roundtrip(self):
        # 1. Genuine bullish CALL + 0DTE contract (same-day expiry 2026-12-15 before 15:30 ET)
        self.now = datetime(2026, 12, 15, 14, 32, tzinfo=UTC)
        state = self._start_hr(
            interval="15m", options=True,
            risk_overrides={"allow_0dte": 1},
            small_portfolio_options_override=True,
            universe={"preset": "custom", "included": ["AAPL"], "focus": {"AAPL": "high"}},
            params={"tier": "very_high", "strategies": ["open_dip_reclaim"], "risk_pct": 0.06, "daily_loss_limit": 0.12},
        )
        run_id = state["run"]["id"]
        self.assertEqual(state["run"]["horizon"], "intraday")
        self.assertTrue(state["run"]["allow_0dte"])
        with transaction(self.db) as c:
            c.execute("UPDATE paper_accounts SET cash='10000' WHERE id='live'")

        # Build 15m bars (same 5m fixture converted? Simpler: seed 15m-aligned 1m bars on day1+day2)
        day1 = datetime(2026, 12, 14, 9, 30, tzinfo=EASTERN)
        day2 = datetime(2026, 12, 15, 9, 30, tzinfo=EASTERN)
        bars_15m = []
        t = day1 - timedelta(days=3)
        # Put 52 warmup 15m bars across prior 2 sessions (Thu Dec 10, Fri Dec 11, Mon Dec 14)
        for d in (datetime(2026, 12, 11, 9, 30, tzinfo=EASTERN), day1):
            p = 100.0 if d.day == 11 else 101.3
            cur = d
            for _ in range(26):
                bars_15m.append(_bar(cur, p, p + 0.35, p - 0.25, p + 0.05, 30000.0))
                p += 0.05
                cur += timedelta(minutes=15)
        last_c = bars_15m[-1]["close"]
        bars_15m.append(_bar(day2, last_c + 0.5, last_c + 1.0, last_c + 0.2, last_c + 0.8, 300000.0))
        bars_15m.append(_bar(day2 + timedelta(minutes=15), last_c + 0.4, last_c + 0.5, last_c - 1.5, last_c - 0.3, 45000.0))
        bars_15m.append(_bar(day2 + timedelta(minutes=30), last_c + 0.1, last_c + 1.5, last_c, last_c + 1.3, 60000.0))
        candle_15m = bars_15m[-1]["timestamp"]  # 10:00-10:15 ET = 15:00-15:15 UTC

        self.now = datetime(2026, 12, 15, 15, 16, tzinfo=UTC)  # 10:16 ET
        now_ms = int(self.now.timestamp() * 1000)
        with transaction(self.db) as c:
            for b in bars_15m:
                start = datetime.fromisoformat(b["timestamp"].replace("Z", "+00:00"))
                for m in range(15):
                    mt = start + timedelta(minutes=m)
                    o = b["open"] if m == 0 else b["close"]
                    h = b["high"] if m == 1 else max(o, b["close"])
                    l = b["low"] if m == 2 else min(o, b["close"])
                    c.execute(
                        """INSERT OR REPLACE INTO webull_bars
                           (symbol, minute, session, acquired, origin, open, high, low, close, volume)
                           VALUES (?, ?, 'RTH', ?, 'test', ?, ?, ?, ?, ?)""",
                        ("AAPL", mt.strftime("%Y-%m-%dT%H:%M:%SZ"), (mt + timedelta(minutes=1)).isoformat(),
                         o, h, l, b["close"], b["volume"] / 15.0),
                    )
        last_px = bars_15m[-1]["close"]
        record_observation(self.db, {
            "id": "AAPL", "price": last_px, "time": now_ms, "kind": "stock_snapshot",
            "bid": last_px - 0.01, "ask": last_px + 0.01, "bid_size": 500, "ask_size": 500,
            "last": last_px, "quote_time_ms": now_ms, "recv_ts_ms": now_ms,
        }, self.now)

        call_0dte = {
            "symbol": "AAPL261215C00105000", "underlying": "AAPL", "kind": "CALL",
            "strike": 105.0, "expiry": "2026-12-15", "bid": 1.48, "ask": 1.50,
            "bid_size": 100, "ask_size": 100, "volume": 5000, "open_interest": 8000,
            "delta": 0.50, "last": 1.49, "time": now_ms, "quote_time_ms": now_ms, "recv_ts_ms": now_ms,
        }
        chain_0dte = {
            "symbol": "AAPL", "spot": last_px, "spot_time": now_ms,
            "expiry": "2026-12-15", "dates": ["2026-12-15"], "contracts": [call_0dte],
        }
        req_call = SnapshotRequest(symbol="AAPL", interval="15m",
                                   timestamp=datetime.fromisoformat(candle_15m.replace("Z", "+00:00")),
                                   short=2, long=3, book="live")
        with patch.object(option_chain, "chain", return_value=chain_0dte), \
             patch.object(option_chain, "listed", return_value=[call_0dte]), \
             patch.object(option_chain, "quotes", return_value={"AAPL261215C00105000": call_0dte}):
            res_call = pa.claim_candle(self.db, run_id, req_call, "Webull")
        self.assertEqual(res_call["status"], "filled", msg=res_call)
        pos_rows = self._rows("SELECT * FROM automation_positions WHERE run=?", run_id)
        self.assertEqual(len(pos_rows), 1)
        self.assertEqual(pos_rows[0]["code"], "AAPL261215C00105000")
        plan = json.loads(pos_rows[0]["exit_plan"])
        self.assertTrue(plan["zero_dte"])
        self.assertIn("15:30", plan["time_cutoff"])

        # 2. Intraday (15m) option position MUST be profile_managed (signal_reversal=False), so opposing -1 pulse does NOT exit it!
        with transaction(self.db) as c:
            held = pa._auto_positions(c, run_id, "AAPL")
        self.assertEqual(len(held), 1)
        self.assertTrue(held[0]["profile"])

        # 3. Pause + run_pause.start_fresh preserves custom params, small_portfolio_options_override, universe, allow_0dte!
        run_pause.pause(self.db, run_id, actor="owner", kind="pause", now=self.now, reason="roundtrip test")
        fresh = run_pause.start_fresh(self.db, run_id, webull_paper=False)
        self.assertEqual(fresh["run"]["strategy"], pa.HIGH_RISK_INTRADAY_STRATEGY)
        self.assertTrue(fresh["run"]["allow_0dte"])
        self.assertTrue(fresh["run"]["small_portfolio_options_override"])
        self.assertEqual(fresh["run"]["universe"]["included"], ["AAPL"])
        self.assertEqual(fresh["run"]["params"]["risk_pct"], 0.06)
        self.assertEqual(fresh["run"]["params"]["daily_loss_limit"], 0.12)

    def test_explicit_tighter_max_position_pct_and_rebased_option_risk_at_execution(self):
        # 1. Explicit tighter risk_overrides["max_position_pct"]=0.10 MUST be enforced at final execution!
        self.now = datetime(2026, 12, 15, 14, 32, tzinfo=UTC)
        state = self._start_hr(
            risk_overrides={"max_position_pct": 0.10},
            params={"tier": "max_risk", "strategies": ["open_dip_reclaim"]},
        )
        run_id = state["run"]["id"]
        with transaction(self.db) as c:
            c.execute("UPDATE paper_accounts SET cash='10000' WHERE id='live'")
            self.assertEqual(pa._effective_max_position_pct(c, "live"), Decimal("0.10"))
            # $1,200 order on $10,000 equity (12% > explicit 10% cap) MUST be refused!
            self.assertIsNotNone(pa._position_size_refusal(c, "live", Decimal("120"), 10))
            self.assertIsNone(pa._position_size_refusal(c, "live", Decimal("100"), 10))

        # 2. Rebased scalp option risk in venues.submit: 5 contracts planned at $5 with $4 stop ($1/sh ATR distance).
        # At refreshed $4.50 ask, _rebase keeps $1/sh distance ($500 risk), NOT $4.50-$4.00 ($250 risk)!
        # On $10,000 equity with high tier (3% = $300 max per-trade risk), $500 risk MUST be rejected!
        pa.stop_automation(self.db, run_id)
        self.now = datetime(2026, 12, 15, 14, 32, tzinfo=UTC)
        state_opt = self._start_hr(
            options=True, params={"tier": "high", "strategies": ["open_dip_reclaim"]},
        )
        run_opt = state_opt["run"]["id"]
        with transaction(self.db) as c:
            c.execute("UPDATE paper_accounts SET cash='10000' WHERE id='live'")
        self.now = datetime(2026, 12, 15, 14, 46, tzinfo=UTC)
        now_ms = int(self.now.timestamp() * 1000)
        bars_up, candle_up = _open_dip_reclaim_bars(1)
        self._seed_bars_and_quote("AAPL", bars_up, self.now)

        # Planned quote at $5.00 ask, then refreshed fill quote drops to $4.50 ask with $1.00 scalp ATR stop!
        call_plan_q = {
            "symbol": "AAPL261218C00105000", "underlying": "AAPL", "kind": "CALL",
            "strike": 105.0, "expiry": "2026-12-18", "bid": 4.96, "ask": 5.00,
            "bid_size": 50, "ask_size": 50, "volume": 1000, "open_interest": 5000,
            "delta": 0.50, "last": 4.98, "time": now_ms, "quote_time_ms": now_ms, "recv_ts_ms": now_ms,
        }
        plan_obj = risk.build_exit_plan(5.00, stop_distance=1.00, take_profit=7.00,
                                        time_cutoff=datetime(2026, 12, 15, 20, 55, tzinfo=UTC),
                                        expiry="2026-12-18", now=self.now)
        from dataclasses import replace as dc_replace
        plan_obj = dc_replace(plan_obj, premium_atr=0.40)
        # Verify rebased risk at $4.50 is $1.00/sh ($500 for 5 contracts > 3% of $10,000 = $300!)
        rebased = pa._rebase(plan_obj.to_dict(), "option", 4.50)
        self.assertAlmostEqual(4.50 - rebased.stop_loss, 1.00, places=4)

        snap_id = "snap-rebased-opt"
        job_id = "job-rebased-opt"
        snap_payload = {
            "id": snap_id, "missing": [], "candles": bars_up,
            "facts": {
                "symbol": "AAPL", "interval": "5m", "candle_timestamp": candle_up,
                "close": bars_up[-1]["close"], "market_data": "recorded",
                "high_risk_entry": {"tier": "high", "risk_pct": 0.03, "exit_profile": legacy_intraday.strategy_exit_profile("open_dip_reclaim", "scalp", legacy_intraday.resolve_config({"tier": "high"})).to_dict()},
                "entry_policy": {"horizon": "scalp", "allow_overnight": False, "exit_profile": legacy_intraday.strategy_exit_profile("open_dip_reclaim", "scalp", legacy_intraday.resolve_config({"tier": "high"})).to_dict()},
                "allowed_order": {"action": "buy", "instrument": "option", "code": "AAPL261218C00105000", "position_id": None, "max_quantity": 5},
                "option_plan": {"action": "buy", "code": "AAPL261218C00105000", "quantity": 5, "limit": "5.00", "exit_plan": plan_obj.to_dict(), "sizing": {}},
                "account": {"book": "live", "cash": "10000", "value": "10000", "shares": 0},
            },
        }
        with transaction(self.db) as c:
            c.execute("INSERT INTO decision_snapshots VALUES (?, ?)", (snap_id, json.dumps(snap_payload)))
            c.execute(
                """INSERT INTO paper_automation_jobs
                   (id, run_id, book, symbol, interval, strategy, candle, cutoff, status, snapshot_id, settings_version)
                   VALUES (?, ?, 'live', 'AAPL', '5m', ?, ?, '2026-12-15T14:45:00+00:00', 'routing', ?, 1)""",
                (job_id, run_opt, pa.HIGH_RISK_INTRADAY_STRATEGY, candle_up, snap_id),
            )
            with self.assertRaises(ValueError) as ctx:
                venues._check_automation_order(
                    c, job_id, "live", "AAPL261218C00105000", True, "BUY", 5, price=Decimal("4.50"),
                )
            self.assertIn("per-trade risk limit", str(ctx.exception))

        # 3. Small-portfolio (<$6,000) 1-contract override MUST NOT waive per-trade risk once current equity >= $6,000!
        pa.stop_automation(self.db, run_opt)
        self.now = datetime(2026, 12, 15, 14, 32, tzinfo=UTC)
        state_sp = self._start_hr(
            options=True, small_portfolio_options_override=True,
            params={"tier": "high", "strategies": ["open_dip_reclaim"]},
        )
        run_sp = state_sp["run"]["id"]
        self.now = datetime(2026, 12, 15, 14, 46, tzinfo=UTC)
        sp_plan = risk.build_exit_plan(10.00, stop_distance=3.50, take_profit=15.00,
                                       time_cutoff=datetime(2026, 12, 15, 20, 55, tzinfo=UTC),
                                       expiry="2026-12-18", now=self.now)
        sp_plan = dc_replace(sp_plan, premium_atr=1.40)
        snap_sp = {
            "id": "snap-sp-opt", "missing": [], "candles": bars_up,
            "facts": {
                "symbol": "AAPL", "interval": "5m", "candle_timestamp": candle_up,
                "close": bars_up[-1]["close"], "market_data": "recorded",
                "high_risk_entry": {"tier": "high", "risk_pct": 0.03, "exit_profile": legacy_intraday.strategy_exit_profile("open_dip_reclaim", "scalp", legacy_intraday.resolve_config({"tier": "high"})).to_dict()},
                "entry_policy": {"horizon": "scalp", "allow_overnight": False, "exit_profile": legacy_intraday.strategy_exit_profile("open_dip_reclaim", "scalp", legacy_intraday.resolve_config({"tier": "high"})).to_dict()},
                "allowed_order": {"action": "buy", "instrument": "option", "code": "AAPL261218C00105000", "position_id": None, "max_quantity": 1},
                "option_plan": {"action": "buy", "code": "AAPL261218C00105000", "quantity": 1, "limit": "10.00",
                                "exit_plan": sp_plan.to_dict(), "sizing": {"small_portfolio_override": True}},
                "account": {"book": "live", "cash": "5900", "value": "5900", "shares": 0},
            },
        }
        with transaction(self.db) as c:
            c.execute("DELETE FROM paper_automation_jobs WHERE id=?", (job_id,))
            c.execute("INSERT INTO decision_snapshots VALUES (?, ?)", ("snap-sp-opt", json.dumps(snap_sp)))
            c.execute(
                """INSERT INTO paper_automation_jobs
                   (id, run_id, book, symbol, interval, strategy, candle, cutoff, status, snapshot_id, settings_version)
                   VALUES (?, ?, 'live', 'AAPL', '5m', ?, ?, '2026-12-15T14:45:00+00:00', 'routing', 'snap-sp-opt', 1)""",
                ("job-sp-opt", run_sp, pa.HIGH_RISK_INTRADAY_STRATEGY, candle_up),
            )
            # Current equity crossed $6,000 ($6,050): 3% budget = $181.50; $350 risk on 1 contract MUST be rejected!
            c.execute("UPDATE paper_accounts SET cash='6050' WHERE id='live'")
            with self.assertRaises(ValueError) as ctx_sp:
                venues._check_automation_order(
                    c, "job-sp-opt", "live", "AAPL261218C00105000", True, "BUY", 1, price=Decimal("10.00"),
                )
            self.assertIn("per-trade risk limit", str(ctx_sp.exception))
            # Below $6,000 ($5,500): override IS still active and 1 contract ($1,000 <= 50% of $5,500) is permitted!
            c.execute("UPDATE paper_accounts SET cash='5500' WHERE id='live'")
            sp_quote = dict(call_plan_q, bid=9.96, ask=10.00, last=9.98)
            venues._check_automation_order(
                c, "job-sp-opt", "live", "AAPL261218C00105000", True, "BUY", 1, quote=sp_quote, price=Decimal("10.00"),
            )


if __name__ == "__main__":
    unittest.main()
