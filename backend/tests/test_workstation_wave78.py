"""Deterministic unit tests for the Wave 7 & Wave 8 SmokeTest fixtures and SQLite verifiers."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from backend import analyzer, paper_automation as pa, recommend, run_pause, strategy_selection
from backend.database import migrate_database
from scripts.workstation_wave78 import (
    AnalyzerFixture,
    SelectionFixture,
    check_wave78_sqlite,
    fixture_news,
    read_strategy_gate_row,
    seed_scorecards,
)

FIXED_NOW = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)


class WorkstationWave78Tests(unittest.TestCase):
    def setUp(self):
        tmp_root = Path(".bullward-local/tmp")
        tmp_root.mkdir(parents=True, exist_ok=True)
        self.tmpdir = TemporaryDirectory(dir=tmp_root, prefix="wave78-fixture-")
        self.db = Path(self.tmpdir.name) / "smoke.sqlite3"
        migrate_database(self.db)
        analyzer.clear_cache()
        strategy_selection._PREVIEW.clear()

    def tearDown(self):
        analyzer.clear_cache()
        strategy_selection._PREVIEW.clear()
        self.tmpdir.cleanup()

    def test_seed_scorecards_uses_real_save_sweep_and_leaves_swing_empty(self):
        seeded = seed_scorecards(self.db, now=FIXED_NOW)
        self.assertEqual(seeded["passing_strategy"], "ema_cross")
        self.assertEqual(seeded["failing_strategy"], "rsi")

        intraday = recommend.load_recommendations(self.db, "intraday", "SPY", now=FIXED_NOW)
        self.assertFalse(intraday["none_pass"])
        self.assertEqual([item["strategy"] for item in intraday["items"]], ["ema_cross"])
        self.assertTrue(intraday["items"][0]["scorecard"]["passed"])
        self.assertEqual([item["strategy"] for item in intraday["failing"]], ["rsi"])
        self.assertFalse(intraday["failing"][0]["scorecard"]["passed"])

        swing = recommend.load_recommendations(self.db, "swing", "SPY", now=FIXED_NOW)
        self.assertTrue(swing["none_pass"])
        self.assertEqual(swing["items"], [])
        self.assertEqual(swing["failing"], [])

    def test_analyzer_fixture_stock_gate_fail_override_and_option_contract(self):
        fx = AnalyzerFixture(clock=lambda: FIXED_NOW)

        stock_ok = asyncio.run(analyzer.analyze({
            "targets": [{"kind": "stock", "symbol": "AAPL", "side": "long"}],
            "horizon": "swing",
            "hold_days": None,
            "reasons": ["breakout", "momentum"],
            "reasoning": "Breakout above prior day high.",
            "side": "long",
            "portfolio_id": "live",
        }, db_path=self.db, sources=fx.sources(), use_cache=False))
        res_ok = stock_ok["results"][0]
        self.assertEqual(res_ok["verdict"], "do")
        self.assertTrue(res_ok["gate"]["passed"])
        self.assertTrue(res_ok["ai"]["used"])
        self.assertFalse(res_ok["ai"]["overridden_by_gate"])
        self.assertGreaterEqual(res_ok["risk"]["quantity"], 1)

        fx.set_mode("gate_fail")
        stock_bad = asyncio.run(analyzer.analyze({
            "targets": [{"kind": "stock", "symbol": "AAPL", "side": "long"}],
            "horizon": "intraday",
            "hold_days": None,
            "reasons": ["earnings"],
            "reasoning": "Forced wide spread check.",
            "side": "long",
            "portfolio_id": "live",
        }, db_path=self.db, sources=fx.sources(), use_cache=False))
        res_bad = stock_bad["results"][0]
        self.assertFalse(res_bad["gate"]["passed"])
        self.assertNotEqual(res_bad["verdict"], "do")
        self.assertEqual(res_bad["verdict"], "avoid")
        self.assertTrue(res_bad["ai"]["overridden_by_gate"])
        self.assertTrue(any(f["code"] == "spread_pct_too_wide" for f in res_bad["gate"]["failures"]))

        fx.set_mode("normal")
        opt = asyncio.run(analyzer.analyze({
            "targets": [{
                "kind": "option",
                "underlying": "AAPL",
                "expiry": fx.expiry,
                "strike": 51.0,
                "right": "call",
            }],
            "horizon": "intraday",
            "hold_days": None,
            "reasons": [],
            "reasoning": "",
            "side": "long",
            "portfolio_id": "live",
        }, db_path=self.db, sources=fx.sources(), use_cache=False))
        res_opt = opt["results"][0]
        self.assertIsNotNone(res_opt["facts"]["option"])
        self.assertEqual(res_opt["facts"]["option"]["volume"], 1500)
        self.assertEqual(res_opt["facts"]["option"]["open_interest"], 3000)
        self.assertTrue(res_opt["gate"]["passed"], res_opt["gate"])
        self.assertGreaterEqual(res_opt["risk"]["quantity"], 1)

    def test_regular_session_clock_is_bounded(self):
        from unittest import mock

        from scripts.workstation_wave78 import regular_session_clock
        saturday = datetime(2026, 12, 19, 15, 0, tzinfo=UTC)
        self.assertEqual(regular_session_clock(saturday), datetime(2026, 12, 18, 15, 30, tzinfo=UTC))
        with mock.patch.object(analyzer, "session_bounds", return_value=None), self.assertRaises(RuntimeError):
            regular_session_clock(saturday)

    def test_fixture_news_offline_shapes(self):
        market = asyncio.run(fixture_news(None, limit=4))
        ticker = asyncio.run(fixture_news("AAPL", limit=4))
        self.assertEqual(market["status"], "ok")
        self.assertTrue(market["items"][0]["macro"])
        self.assertEqual(ticker["status"], "ok")
        self.assertEqual(ticker["ticker"], "AAPL")

    def test_check_wave78_sqlite_verifies_auto_selection_and_rejects_missing_confirmation(self):
        recommend.set_gate(self.db, {"pass_bar": {"min_profit_factor": 1.6}, "tax_rate": 0.25}, now=FIXED_NOW)
        custom_row = read_strategy_gate_row(self.db)
        self.assertTrue(custom_row["present"])
        self.assertAlmostEqual(custom_row["pass_bar"]["min_profit_factor"], 1.6)
        self.assertAlmostEqual(custom_row["tax_rate"], 0.25)

        recommend.set_gate(self.db, {"pass_bar": {"min_profit_factor": 1.3}, "tax_rate": 0.35}, now=FIXED_NOW)
        seed_scorecards(self.db, now=FIXED_NOW)

        # Prompt 78 E: the paid AI preview (offline fixture) picks SPY; untested MSFT is confirmed at start, then
        # left watch-only on a second start and confirmed on the live run.
        router = SelectionFixture()
        preview = asyncio.run(strategy_selection.preview(self.db, ["SPY", "MSFT"], horizon="intraday", interval="15m",
                                                         use_ai=True, ask=router))
        proposal = next(item for item in preview["items"] if item["symbol"] == "MSFT")["proposal"][0]["strategy"]
        start = dict(symbol="SPY", symbols=["SPY", "MSFT"], interval="15m", horizon="intraday", book="live",
                     selection="auto")
        confirmed = pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, **start, confirmed={"MSFT": proposal}))
        run_pause.pause(self.db, confirmed["run"]["id"], now=FIXED_NOW)
        run_pause.resume(self.db, confirmed["run"]["id"], now=FIXED_NOW)
        pa.stop_automation(self.db, confirmed["run"]["id"])
        later = pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, **start))
        strategy_selection.confirm(self.db, later["run"]["id"], "MSFT", proposal)
        pa.stop_automation(self.db, later["run"]["id"])
        for run in (confirmed, later):
            strategy_selection.forget(run["run"]["id"])

        state = {
            "gate_db_custom": custom_row,
            "automation_starts": [
                {"symbols": ["SPY", "MSFT"], "horizon": "intraday", "selection": "auto", "strategy": None,
                 "confirmed": {"MSFT": proposal}},
                {"symbols": ["SPY", "MSFT"], "horizon": "intraday", "selection": "auto", "strategy": None,
                 "confirmed": {}},
            ],
            "selection_calls": router.calls,
            "analyzer_calls": [
                {"mode": "normal", "horizon": "swing", "reasons": ["Breakout"], "reasoning": "ok", "targets": [{"kind": "stock"}]},
                {"mode": "gate_fail", "horizon": "intraday", "reasons": ["Earnings"], "reasoning": "bad", "targets": [{"kind": "stock"}]},
                {"mode": "normal", "horizon": "intraday", "reasons": [], "reasoning": "", "targets": [{"kind": "option"}]},
            ],
        }
        check_wave78_sqlite(self.db, state)

        bad_state = {**state, "gate_db_custom": {"present": False}}
        with self.assertRaises(AssertionError):
            check_wave78_sqlite(self.db, bad_state)
        unconfirmed = {**state, "automation_starts": state["automation_starts"][1:]}
        with self.assertRaises(AssertionError):
            check_wave78_sqlite(self.db, unconfirmed)


if __name__ == "__main__":
    unittest.main()
