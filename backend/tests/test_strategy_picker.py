"""Tier 2 strategy picker: clamping, fallback, walk-forward isolation and zero model calls in the loop."""
import asyncio
from contextlib import closing
from datetime import timedelta
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from backend import backtest, strategy_picker
from backend.backtest import run_backtest
from backend.observations import initialize_database
from backend.strategy_picker import (choose_plan, fallback_plan, rank_models, resolve_model, training_bars,
                                     training_snapshot, validate_plan)
from backend.tests.test_backtest_engine import OPEN, request
import sqlite3

try:
    import pytest
except ImportError:  # pragma: no cover - unittest-only environments
    pytest = None


def _mark(name):
    return getattr(pytest.mark, name) if pytest is not None else (lambda obj: obj)

DAY = timedelta(days=1)


def seed_bars(db, days, symbol="TEST", start=OPEN, scale=1.0):
    """Write provider minute bars (webull_bars) for consecutive sessions starting at `start`."""
    with closing(sqlite3.connect(db)) as connection, connection:
        for day in range(days):
            session = start + day * DAY
            for index in range(390):
                minute = session + timedelta(minutes=index)
                base = 100 + 2 * math.sin((day * 390 + index) / 40) + 0.3 * math.sin(index / 4)
                o = base * scale
                c = (base + 0.05 * math.sin(index)) * scale
                connection.execute("INSERT INTO webull_bars VALUES (?,?,?,?,?,?,?,?,?,?)", (
                    symbol, minute.strftime("%Y-%m-%dT%H:%M:%SZ"), "RTH", "2026-12-01T00:00:00+00:00", "test",
                    o, max(o, c) + 0.04, min(o, c) - 0.04, c, 1000 + index))


GOOD = {
    "candidates": [
        {"strategy": "MACD+RSI", "parameters": [{"component": "macd", "name": "fast", "value": 1},
                                                {"component": "macd", "name": "slow", "value": 500},
                                                {"component": "rsi", "name": "evil", "value": 3}],
         "rationale": "Trend days."},
        {"strategy": "not-a-strategy", "parameters": [], "rationale": ""},
        {"strategy": "rsi+ema+vwap", "parameters": [{"component": "ema_cross", "name": "short", "value": 40},
                                                    {"component": "ema_cross", "name": "long", "value": 10}],
         "rationale": "Range days."},
    ],
    "regime_schedule": {"trend": "MACD+RSI", "range": "ORB+VWAP"},
    "risk": {"risk_pct": 0.5, "stop_atr": 0.1, "target_atr": "x"},
    "rationale": "x" * 5000,
}


class ValidationTests(unittest.TestCase):
    def test_clamps_and_drops_untrusted_output(self):
        plan = validate_plan(json.dumps(GOOD), {"grid": []}, request())
        self.assertEqual([c["strategy"] for c in plan["candidates"]], ["MACD+RSI", "RSI+EMA+VWAP"])
        self.assertEqual(plan["settings"]["MACD+RSI"]["macd"], {"fast": 2, "slow": 100})
        self.assertNotIn("evil", plan["settings"]["MACD+RSI"]["rsi"])
        self.assertEqual(plan["settings"]["RSI+EMA+VWAP"]["ema_cross"], {})  # short >= long reset to defaults
        # ORB+VWAP is not a candidate; a schedule that only names the primary collapses to none.
        self.assertEqual(plan["regime_schedule"], {})
        self.assertIn("ORB+VWAP", " ".join(plan["adjustments"]))
        self.assertEqual(plan["risk"], {"risk_pct": 0.02, "stop_atr": 0.5, "target_atr": 2.0})
        self.assertLessEqual(len(plan["rationale"]), strategy_picker.MAX_TEXT)
        joined = " ".join(plan["adjustments"])
        for fragment in ("macd.fast", "rsi.evil", "not-a-strategy", "risk_pct", "target_atr"):
            self.assertIn(fragment, joined)

    def test_rejects_plans_without_a_registry_strategy(self):
        for raw in ({"candidates": [{"strategy": "buy everything"}]}, {"candidates": []}, [], "not json"):
            with self.assertRaises(ValueError):
                validate_plan(raw, {"grid": []}, request())

    def test_flat_schedule_is_allowed(self):
        raw = {**GOOD, "regime_schedule": {"trend": "MACD+RSI", "range": "flat"}}
        self.assertEqual(validate_plan(raw, {"grid": []}, request())["regime_schedule"],
                         {"trend": "MACD+RSI", "range": "flat"})


class FallbackTests(unittest.TestCase):
    snapshot = {"grid": [{"strategy": "RSI+ADX", "settings": {"rsi": {}, "adx": {}}, "score": 1.5,
                          "metrics": {"trades": 4}}], "features": {}}

    def test_missing_key_uses_best_in_sample_candidate(self):
        with mock.patch.object(strategy_picker, "_api_key", return_value=""):
            plan = asyncio.run(choose_plan(self.snapshot, request()))
        self.assertEqual((plan["source"], plan["primary"]), ("fallback", "RSI+ADX"))
        self.assertIn("No OpenAI key", plan["fallback_reason"])

    def test_model_errors_fall_back_without_leaking_messages(self):
        async def broken(payload):
            raise RuntimeError("Incorrect API key provided: sk-secret-123")

        async def garbage(payload):
            return "m", "{not json"

        for ask in (broken, garbage):
            plan = asyncio.run(choose_plan(self.snapshot, request(), ask=ask))
            self.assertEqual(plan["source"], "fallback")
            self.assertNotIn("sk-secret", json.dumps(plan))

    def test_no_training_grid_never_calls_model(self):
        ask = mock.AsyncMock()
        plan = asyncio.run(choose_plan({"grid": [], "features": {"bars": 0}}, request(), ask=ask))
        ask.assert_not_called()
        self.assertEqual((plan["source"], plan["primary"]), ("fallback", "RSI+EMA+VWAP"))

    def test_fallback_without_grid(self):
        plan = fallback_plan({"grid": []}, request(), "reason")
        self.assertEqual(plan["primary"], "RSI+EMA+VWAP")


class ModelChoiceTests(unittest.TestCase):
    def test_rank_models_prefers_highest_general_model(self):
        ids = ["gpt-4.1-mini", "gpt-6-luna", "gpt-5.5", "gpt-7-pro", "gpt-6-realtime", "text-embedding-3"]
        self.assertEqual(rank_models(ids, "gpt-6-luna"), "gpt-6-luna")
        self.assertEqual(rank_models(ids + ["gpt-6.5"], "gpt-6-luna"), "gpt-6.5")
        self.assertEqual(rank_models(["whisper-1"], "gpt-6-luna"), "gpt-6-luna")

    def test_explicit_setting_and_discovery_failure(self):
        with mock.patch.dict("os.environ", {"BULLWARD_REASONING_MODEL": "gpt-test"}):
            self.assertEqual(asyncio.run(resolve_model(object())), "gpt-test")

        class Broken:
            class models:
                @staticmethod
                async def list():
                    raise ConnectionError("offline")

        strategy_picker._model_cache.update(id=None, at=0.0)
        with mock.patch.dict("os.environ", {"BULLWARD_REASONING_MODEL": ""}):
            self.assertEqual(asyncio.run(resolve_model(Broken())), strategy_picker.configured_model())
        strategy_picker._model_cache.update(id=None, at=0.0)


class WalkForwardTests(unittest.TestCase):
    @_mark("slow")
    def test_training_uses_only_pre_start_bars_and_plan_runs_without_model_in_loop(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "test.sqlite3"
            initialize_database(db)
            # July 6-10 2026 (Mon-Fri) for training, July 13 test day.
            train_open = OPEN - 9 * DAY
            for offset in (0, 1, 2, 3, 4):
                seed_bars(db, 1, start=train_open + offset * DAY)
            test_day = OPEN - 2 * DAY
            seed_bars(db, 1, start=test_day)
            req = request(strategy="ai", start=test_day, end=test_day + timedelta(hours=7), train_days=3)
            bars = training_bars(db, req)
            self.assertTrue(bars)
            self.assertTrue(all(bar["timestamp"] < test_day.strftime("%Y-%m-%dT%H:%M:%SZ") for bar in bars))
            self.assertEqual(len({bar["timestamp"][:10] for bar in bars}), 3)
            before = training_snapshot(db, req)
            # Rewriting the test day (and later) must not change what the picker sees.
            with closing(sqlite3.connect(db)) as connection, connection:
                connection.execute("DELETE FROM webull_bars WHERE minute >= ?", (test_day.strftime("%Y-%m-%dT%H:%M:%SZ"),))
            seed_bars(db, 1, start=test_day, scale=3.0)
            self.assertEqual(training_snapshot(db, req), before)
            self.assertTrue(before["grid"])

            calls = []

            async def ask(payload):
                calls.append(payload)
                text = json.dumps(payload)
                self.assertNotIn("TEST", text)  # anonymized symbol
                self.assertNotIn(test_day.strftime("%Y-%m-%d"), text)
                return "mock-model", json.dumps({
                    "candidates": [{"strategy": "RSI+ADX", "parameters": [], "rationale": "r"},
                                   {"strategy": "ema_cross", "parameters": [], "rationale": "e"}],
                    "regime_schedule": {"trend": "RSI+ADX", "range": "ema_cross"},
                    "risk": {"risk_pct": 0.004, "stop_atr": 2, "target_atr": 3}, "rationale": "plan"})

            result = run_backtest(db, req, ask=ask)
            self.assertEqual(len(calls), 1)
            plan = result["report"]["plan"]
            self.assertEqual((plan["source"], plan["model"], plan["primary"]), ("model", "mock-model", "RSI+ADX"))
            self.assertEqual(plan["regime_schedule"], {"trend": "RSI+ADX", "range": "ema_cross"})
            self.assertEqual(result["report"]["risk"], {"risk_pct": 0.004, "stop_atr": 2.0, "target_atr": 3.0})
            for trade in result["report"]["trades"]:
                self.assertIn(trade["strategy"], ("RSI+ADX", "ema_cross"))


if __name__ == "__main__":
    unittest.main()
