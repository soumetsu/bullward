"""Tests for engine polish: server chart rendering opt-in, pooled httpx2 news relevance judge,
multi-timeframe EntryEngine (5m/15m/1h), and walk-forward ranking in strategy_picker.
Zero network: fake clocks and httpx2 MockTransport only.
"""
import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
import io
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from backend import (
    automation_engine as engine,
    chart_render,
    database,
    decisions,
    news,
    paper,
    paper_automation as pa,
    strategy_picker,
)
from backend.news import httpx
from backend.observations import initialize_database, record_observation
from backend.paper import transaction
from backend.tests.test_backtest_engine import OPEN as BT_OPEN, request as bt_request
from backend.tests.test_strategy_picker import DAY, seed_bars

try:
    import pytest
except ImportError:  # pragma: no cover - unittest-only environments
    pytest = None


def _mark(name):
    return getattr(pytest.mark, name) if pytest is not None else (lambda obj: obj)

ENV = {
    news.KEY_NAME: "",
    news.ENABLE_NAME: "",
    "BULLWARD_AI_SUPERVISOR": "",
    "OPENAI_API_KEY": "",
    "OPEN_API_KEY": "",
    "WEBULL_API_KEY": "",
    "WEBULL_API_SECRET": "",
    "WEBULL_PAPER_API_KEY": "",
    "WEBULL_PAPER_API_SECRET": "",
}
NOW = [datetime(2026, 12, 15, 16, 0, 30, tzinfo=UTC)]  # Tuesday 11:00:30 ET (EST = UTC-5)


class FakeClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW[0] if tz is None or tz is UTC else NOW[0].astimezone(tz)


def trade(db, price, at, symbol="AAPL"):
    message = {"id": symbol, "price": price, "time": int(at.timestamp() * 1000), "kind": "stock_snapshot"}
    return record_observation(db, message, at)


def store_bar(db, symbol, minute, close, *, acquired=None, session="RTH"):
    acq = (acquired or (minute + timedelta(minutes=1))).astimezone(UTC).isoformat(timespec="microseconds")
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO webull_bars VALUES (?,?,?,?,?,?,?,?,?,?)",
            (symbol, minute.strftime("%Y-%m-%dT%H:%M:%SZ"), session, acq, "test",
             close - 0.1, close + 0.2, close - 0.2, close, 1000),
        )


# --------------------------------------------------------------------------- Task 1: Server chart rendering wiring

class ServerChartRenderWiringTests(unittest.TestCase):
    def setUp(self):
        NOW[0] = datetime(2026, 12, 15, 16, 0, 30, tzinfo=UTC)
        self.directory = TemporaryDirectory(dir=Path.cwd())
        self.db = Path(self.directory.name) / "chart_wiring.sqlite3"
        initialize_database(self.db)
        self.env = patch.dict(os.environ, ENV)
        self.env.start()
        news.clear_cache()
        news.clear_relevance_cache()
        self.clocks = [patch.object(module, "datetime", FakeClock) for module in (pa, decisions, paper, engine)]
        for clock in self.clocks:
            clock.start()
        # Rising prices so SMA(2) crosses above SMA(3) cleanly at 15:59.
        base = datetime(2026, 12, 15, 15, 50, tzinfo=UTC)
        prices = [100, 100, 100, 100, 100, 99, 98, 98, 98, 104]
        for idx, price in enumerate(prices):
            trade(self.db, price, base + timedelta(minutes=idx, seconds=10))
        self.asked = []

    def tearDown(self):
        for clock in self.clocks:
            clock.stop()
        news.close()
        news.clear_cache()
        news.clear_relevance_cache()
        self.env.stop()
        self.directory.cleanup()

    def make_decide(self):
        def decide(db_path, snapshot_id, image_url=None):
            def ask(snapshot, questions, image=None, context=None):
                self.asked.append(image)
                sma_cross = (snapshot["facts"].get("sma") or {}).get("crossover") or "none"
                answers = {
                    decisions.QUESTION_NAME: "wait",
                    "action": "wait",
                    "crossover": sma_cross,
                    "evidence": "sufficient",
                    "verdict": "accept",
                }
                return {
                    "answers": [
                        {"type": "choice", "name": q["name"], "choice": answers.get(q["name"], q["choices"][0]["value"])}
                        for q in questions
                    ]
                }
            return decisions.request_decision(db_path, snapshot_id, ask=ask, image_url=image_url)
        return decide

    def start_run(self, **kwargs):
        started = datetime(2026, 12, 15, 15, 59, 0, tzinfo=UTC)
        state = pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book="live", **kwargs))
        run_id = state["run"]["id"]
        with transaction(self.db) as c:
            c.execute("UPDATE paper_automation_runs SET started_at=? WHERE id=?", (started.isoformat(), run_id))
        return run_id, state

    def test_v3_database_migrates_to_v4_with_chart_image_default_false(self):
        path = Path(self.directory.name) / "v3_upgrade.sqlite3"
        # Build a schema at v3 (without chart_image), insert a run + settings, then migrate to v4.
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("PRAGMA foreign_keys = ON")
            for version in (1, 2, 3):
                database.PRIMARY_MIGRATIONS[version](conn)
                conn.execute(f"PRAGMA user_version = {version}")
            conn.execute("CREATE TABLE schema_metadata (kind TEXT PRIMARY KEY, version INTEGER NOT NULL)")
            conn.execute("INSERT INTO schema_metadata VALUES ('primary', 3)")
            conn.execute(
                """INSERT INTO paper_automation_runs
                   (id, book, symbol, interval, strategy, short_window, long_window, started_at, test_mode)
                   VALUES ('r-old', 'live', 'AAPL', '1m', 'sma-crossover-v1', 2, 3, '2026-12-15T15:00:00+00:00', 0)"""
            )
            conn.execute(
                "INSERT INTO automation_run_settings VALUES ('r-old', 'ai', 0, 0, 0, '{}')"
            )
        database.migrate_database(path)
        with closing(sqlite3.connect(path)) as conn:
            conn.row_factory = sqlite3.Row
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], database.SCHEMA_VERSION)
            row = conn.execute("SELECT chart_image FROM automation_run_settings WHERE run='r-old'").fetchone()
            self.assertEqual(row["chart_image"], 0)
            cfg = pa._settings(conn, "r-old")
            self.assertIs(cfg["chart_image"], False)

    def test_chart_image_defaults_false_and_skips_renderer(self):
        self.assertIs(pa.AutomationStart().chart_image, False)
        run_id, state = self.start_run(mode="openai")
        self.assertIs(state["chart_image"], False)
        self.assertIs(state["run"]["chart_image"], False)
        eng = engine.EntryEngine(self.db, "Webull", decide=self.make_decide())
        _, awaiting = eng.claim_pass()
        self.assertEqual(len(awaiting), 1)
        with patch.object(chart_render, "render_snapshot_capture_async", wraps=chart_render.render_snapshot_capture_async) as spy:
            eng.analyze(run_id, awaiting[0]["id"])
            spy.assert_not_called()
        self.assertEqual(set(self.asked), {None})
        final = pa.automation_state(self.db, run_id)
        self.assertIsNone(final["jobs"][0]["capture"])

    @_mark("thread")
    def test_chart_image_true_renders_async_and_records_server_provenance(self):
        run_id, state = self.start_run(mode="openai", chart_image=True)
        self.assertIs(state["chart_image"], True)
        self.assertIs(state["run"]["chart_image"], True)
        eng = engine.EntryEngine(self.db, "Webull", decide=self.make_decide())
        _, awaiting = eng.claim_pass()
        self.assertEqual(len(awaiting), 1)
        with patch.object(chart_render, "render_snapshot_capture_async", wraps=chart_render.render_snapshot_capture_async) as spy:
            asyncio.run(eng.analyze_async(run_id, awaiting[0]["id"]))
            spy.assert_called_once()
        # Both analyst and reviewer saw the rendered PNG data URL.
        self.assertEqual(len(self.asked), 2)
        self.assertTrue(all(isinstance(img, str) and img.startswith("data:image/png;base64,") for img in self.asked))
        final = pa.automation_state(self.db, run_id)
        job = final["jobs"][0]
        self.assertEqual(job["capture"]["source"], "server")
        saved = decisions.get_decision(self.db, job["decision_id"])
        self.assertEqual(saved["capture"]["source"], "server")
        self.assertEqual(saved["visual_comparison"]["status"], "matches")
        self.assertIsNotNone(decisions.get_capture(self.db, job["decision_id"]))

    def test_chart_image_falls_back_to_facts_only_when_evidence_mismatches(self):
        run_id, _ = self.start_run(mode="openai", chart_image=True)
        eng = engine.EntryEngine(self.db, "Webull", decide=self.make_decide())
        _, awaiting = eng.claim_pass()
        mismatch = {"readable": True, "crossover": "none", "matches_facts": False, "reason": "disagrees"}
        with patch.object(chart_render, "rendered_evidence", return_value=mismatch), \
             patch.object(chart_render, "render_snapshot_capture_async", new_callable=AsyncMock) as spy:
            eng.analyze(run_id, awaiting[0]["id"])
            spy.assert_not_called()
        self.assertEqual(set(self.asked), {None})
        final = pa.automation_state(self.db, run_id)
        self.assertIsNone(final["jobs"][0]["capture"])

    def test_non_openai_run_never_persists_chart_image_true(self):
        _, state = self.start_run(mode="sma", chart_image=True)
        self.assertIs(state["chart_image"], False)
        self.assertIs(state["run"]["chart_image"], False)


# --------------------------------------------------------------------------- Task 2: Pooled httpx2 news relevance judge

class NewsPooledJudgeTests(unittest.TestCase):
    MASSIVE_SECRET = "sk-massive-SECRET-999"
    OPENAI_SECRET = "sk-openai-SECRET-888"

    def setUp(self):
        self.env = patch.dict(os.environ, {
            news.KEY_NAME: self.MASSIVE_SECRET,
            news.ENABLE_NAME: "",
            "OPENAI_API_KEY": self.OPENAI_SECRET,
            "OPEN_API_KEY": "",
        })
        self.env.start()
        news.clear_cache()
        news.clear_relevance_cache()

    def tearDown(self):
        news.close()
        asyncio.run(news.aclose())
        news._transport_override[0] = None
        news._openai_transport_override[0] = None
        news.clear_cache()
        news.clear_relevance_cache()
        self.env.stop()

    def test_news_module_uses_httpx2_and_zero_urllib(self):
        import ast
        source = (Path(__file__).resolve().parents[1] / "news.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertIn("httpx2", imported)
        self.assertNotIn("urllib", imported)
        self.assertNotIn("http", imported)

    def test_async_and_sync_judge_route_through_pooled_httpx2_and_preserve_secrecy(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={
                "answers": [
                    {"type": "choice", "name": "material", "choice": "yes"},
                    {"type": "choice", "name": "reason", "choice": "earnings"},
                    {"type": "choice", "name": "horizon", "choice": "intraday"},
                ]
            })

        async def async_handler(request):
            return handler(request)

        news.install_openai_transport(httpx.MockTransport(handler))
        verdict = news.judge_relevance_sync({"symbol": "AAPL", "headlines": "- Apple beats"})
        self.assertEqual(verdict, {"material": True, "reason": "earnings", "horizon": "intraday"})
        self.assertEqual(seen[0].url.host, "api.openai.com")
        self.assertEqual(seen[0].url.path, "/v1/decisions")
        self.assertEqual(seen[0].headers["authorization"], f"Bearer {self.OPENAI_SECRET}")

        news._openai_transport_override[0] = httpx.MockTransport(async_handler)
        verdict_async = asyncio.run(news.judge_relevance_async({"symbol": "AAPL", "headlines": "- Apple beats"}))
        self.assertEqual(verdict_async, verdict)

        # Errors never leak the secret key.
        stream = io.StringIO()
        log_handler = logging.StreamHandler(stream)
        root = logging.getLogger()
        root.addHandler(log_handler)
        try:
            def broken(request):
                raise httpx.ConnectError(f"boom {self.OPENAI_SECRET}")
            news.install_openai_transport(httpx.MockTransport(broken))
            with self.assertRaises(ValueError) as ctx:
                news.judge_relevance_sync({"symbol": "AAPL", "headlines": "- x"})
            self.assertNotIn(self.OPENAI_SECRET, str(ctx.exception))
            self.assertNotIn(self.OPENAI_SECRET, stream.getvalue())
        finally:
            root.removeHandler(log_handler)

    def test_decision_news_async_populates_shared_cache_and_analyze_uses_httpx2_judge(self):
        now = datetime.now(UTC)
        published = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        massive_calls, openai_calls = [], []

        async def massive_async(request):
            massive_calls.append(request)
            items = [{"id": "n1", "title": "Apple beats quarterly earnings", "published_utc": published,
                      "tickers": ["AAPL"], "keywords": ["earnings"], "publisher": {"name": "Wire"},
                      "article_url": "https://example.com/1", "insights": []}] if "ticker" in dict(request.url.params) else []
            return httpx.Response(200, json={"status": "OK", "results": items})

        async def openai_async(request):
            openai_calls.append(request)
            return httpx.Response(200, json={
                "answers": [
                    {"type": "choice", "name": "material", "choice": "yes"},
                    {"type": "choice", "name": "reason", "choice": "earnings"},
                    {"type": "choice", "name": "horizon", "choice": "intraday"},
                ]
            })

        news._transport_override[0] = httpx.MockTransport(massive_async)
        news._openai_transport_override[0] = httpx.MockTransport(openai_async)

        first = asyncio.run(news.decision_news_async("AAPL", news_mode="auto", now=now))
        self.assertTrue(first["used"])
        self.assertEqual((first["status"], first["category"], first["horizon"]), ("judged", "earnings", "intraday"))
        self.assertEqual(len(openai_calls), 1)
        self.assertEqual(len(massive_calls), 2)

        # Sync decision_news hits the shared cache without any urllib or second HTTP call.
        second = news.decision_news("AAPL", news_mode="auto", now=now, judge=news.judge_relevance)
        self.assertTrue(second["cached"])
        self.assertTrue(second["used"])
        self.assertEqual(len(openai_calls), 1)

    def test_analyze_candle_passes_httpx2_judge_to_request_decision(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            db = Path(directory) / "news_judge.sqlite3"
            initialize_database(db)
            NOW[0] = datetime(2026, 12, 15, 16, 0, 30, tzinfo=UTC)
            with patch.object(pa, "datetime", FakeClock), patch.object(decisions, "datetime", FakeClock), \
                 patch.object(paper, "datetime", FakeClock), patch.object(engine, "datetime", FakeClock):
                base = datetime(2026, 12, 15, 15, 55, tzinfo=UTC)
                for idx, price in enumerate([104, 103, 102, 101, 105]):
                    trade(db, price, base + timedelta(minutes=idx, seconds=5))
                state = pa.start_automation(db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book="live", mode="openai"))
                run_id = state["run"]["id"]
                with transaction(db) as c:
                    c.execute("UPDATE paper_automation_runs SET started_at=? WHERE id=?",
                              (datetime(2026, 12, 15, 15, 59, 0, tzinfo=UTC).isoformat(), run_id))
                eng = engine.EntryEngine(db, "Webull")
                _, awaiting = eng.claim_pass()
                self.assertEqual(len(awaiting), 1)
                seen_kwargs = {}

                def fake_request_decision(db_path, snapshot_id, **kwargs):
                    seen_kwargs.update(kwargs)
                    return decisions.request_decision(
                        db_path, snapshot_id,
                        ask=lambda snap, qs, img=None, ctx=None: {
                            "answers": [{"type": "choice", "name": q["name"], "choice": "wait" if q["name"] == decisions.QUESTION_NAME else "accept"} for q in qs]
                        },
                        image_url=kwargs.get("image_url"),
                        news_judge=kwargs.get("news_judge"),
                    )

                # Patch pa.request_decision so `_call_decide` recognizes it as the default request_decision.
                with patch.object(pa, "request_decision", fake_request_decision):
                    pa.analyze_candle(db, run_id, awaiting[0]["id"], pa.AutomationAnalysis(), fake_request_decision)
                self.assertIs(seen_kwargs.get("news_judge"), news.judge_relevance)


# --------------------------------------------------------------------------- Task 3: Multi-timeframe EntryEngine

class MultiTimeframeEngineTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory(dir=Path.cwd())
        self.db = Path(self.directory.name) / "mtf.sqlite3"
        initialize_database(self.db)
        self.env = patch.dict(os.environ, ENV)
        self.env.start()
        self.clocks = [patch.object(module, "datetime", FakeClock) for module in (pa, decisions, paper, engine)]
        for clock in self.clocks:
            clock.start()
        self.engine = engine.EntryEngine(self.db, "Webull")

    def tearDown(self):
        for clock in self.clocks:
            clock.stop()
        self.env.stop()
        self.directory.cleanup()

    def start_run(self, interval, started, **extra):
        state = pa.start_automation(
            self.db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book="live", mode="sma", interval=interval, **extra),
        )
        run_id = state["run"]["id"]
        with transaction(self.db) as c:
            c.execute("UPDATE paper_automation_runs SET started_at=? WHERE id=?", (started.isoformat(), run_id))
        return run_id

    def jobs(self, run_id):
        with closing(sqlite3.connect(self.db)) as c:
            c.row_factory = sqlite3.Row
            return [dict(r) for r in c.execute("SELECT * FROM paper_automation_jobs WHERE run_id=? ORDER BY candle", (run_id,))]

    def test_5m_aligned_buckets_forming_exclusion_idempotency_and_restart(self):
        # Tuesday Dec 15 2026: RTH open = 14:30Z (09:30 ET).
        # Seed 1m bars for 14:30 .. 14:49 (four 5m buckets: 14:30, 14:35, 14:40, 14:45).
        open_utc = datetime(2026, 12, 15, 14, 30, tzinfo=UTC)
        # Include a pre-market trade at 14:25Z which must NEVER be claimed in RTH.
        trade(self.db, 99.0, datetime(2026, 12, 15, 14, 25, 10, tzinfo=UTC))
        for m in range(20):
            trade(self.db, 100.0 + (m % 5), open_utc + timedelta(minutes=m, seconds=10))
        # Run starts at 14:38Z (mid-bucket 14:35..14:40).
        NOW[0] = datetime(2026, 12, 15, 14, 39, 50, tzinfo=UTC)
        run_id = self.start_run("5m", started=datetime(2026, 12, 15, 14, 38, tzinfo=UTC))

        # At 14:39:50Z: 14:30..14:35 ended before started_at; 14:35..14:40 is still forming!
        self.assertEqual(self.engine.claim_pass(), ([], []))

        # At 14:40:05Z: 14:35..14:40 has JUST completed!
        NOW[0] = datetime(2026, 12, 15, 14, 40, 5, tzinfo=UTC)
        events, _ = self.engine.claim_pass()
        self.assertEqual([e[2] for e in events], ["2026-12-15T14:35:00Z"])
        # Idempotent on immediate retry.
        self.assertEqual(self.engine.claim_pass(), ([], []))

        # Simulate backend restart at 14:45:10Z: resumes and claims only the new 14:40..14:45 bucket.
        pa.stop_previous_runs(self.db)
        self.assertEqual(pa.automation_state(self.db, run_id)["run"]["enabled"], 1)
        fresh = engine.EntryEngine(self.db, "Webull")
        NOW[0] = datetime(2026, 12, 15, 14, 45, 10, tzinfo=UTC)
        events, _ = fresh.claim_pass()
        self.assertEqual([e[2] for e in events], ["2026-12-15T14:40:00Z"])
        self.assertEqual([j["candle"] for j in self.jobs(run_id)], ["2026-12-15T14:35:00Z", "2026-12-15T14:40:00Z"])
        self.assertEqual(fresh.claim_pass(), ([], []))

    def test_15m_aligned_buckets_with_webull_bars_and_no_future_leakage(self):
        # RTH open 14:30Z -> 15m buckets: 14:30..14:45, 14:45..15:00, 15:00..15:15.
        open_utc = datetime(2026, 12, 15, 14, 30, tzinfo=UTC)
        for m in range(45):
            minute = open_utc + timedelta(minutes=m)
            store_bar(self.db, "AAPL", minute, 150.0 + (m % 7), acquired=minute + timedelta(minutes=1))
        NOW[0] = datetime(2026, 12, 15, 14, 59, 30, tzinfo=UTC)
        run_id = self.start_run("15m", started=datetime(2026, 12, 15, 14, 46, tzinfo=UTC))
        # At 14:59:30Z: 14:30..14:45 ended before start; 14:45..15:00 still forming.
        self.assertEqual(self.engine.claim_pass(), ([], []))

        # At 15:00:15Z: 14:45..15:00 is completed; 15:00..15:15 is in the future (must not be seen).
        NOW[0] = datetime(2026, 12, 15, 15, 0, 15, tzinfo=UTC)
        events, _ = self.engine.claim_pass()
        self.assertEqual([e[2] for e in events], ["2026-12-15T14:45:00Z"])
        self.assertEqual(self.jobs(run_id)[0]["interval"], "15m")

        # Advance to 15:15:05Z -> claims 15:00..15:15 once.
        NOW[0] = datetime(2026, 12, 15, 15, 15, 5, tzinfo=UTC)
        events, _ = self.engine.claim_pass()
        self.assertEqual([e[2] for e in events], ["2026-12-15T15:00:00Z"])
        self.assertEqual([j["candle"] for j in self.jobs(run_id)], ["2026-12-15T14:45:00Z", "2026-12-15T15:00:00Z"])

    @_mark("slow")
    def test_1h_buckets_including_30m_session_close_clip_in_et(self):
        # Dec 15 2026 RTH: 14:30Z (09:30 ET) .. 21:00Z (16:00 ET).
        # 1h buckets: 14:30..15:30, ..., 19:30..20:30, and clipped final bucket 20:30..21:00 (30m).
        start_utc = datetime(2026, 12, 15, 14, 30, tzinfo=UTC)
        for m in range(390):
            minute = start_utc + timedelta(minutes=m)
            store_bar(self.db, "AAPL", minute, 200.0 + math.sin(m / 20), acquired=minute + timedelta(minutes=1))
        # Start before 19:30..20:30 completes.
        NOW[0] = datetime(2026, 12, 15, 20, 29, 0, tzinfo=UTC)
        run_id = self.start_run("1h", started=datetime(2026, 12, 15, 19, 45, tzinfo=UTC))
        self.assertEqual(self.engine.claim_pass(), ([], []))

        # At 20:30:10Z: 19:30..20:30 completes.
        NOW[0] = datetime(2026, 12, 15, 20, 30, 10, tzinfo=UTC)
        events, _ = self.engine.claim_pass()
        self.assertEqual([e[2] for e in events], ["2026-12-15T19:30:00Z"])

        # At 20:59:30Z: final 20:30..21:00 bucket is still forming.
        NOW[0] = datetime(2026, 12, 15, 20, 59, 30, tzinfo=UTC)
        self.assertEqual(self.engine.claim_pass(), ([], []))

        # At 21:00:10Z: final clipped 30-minute bucket 20:30..21:00 completes!
        NOW[0] = datetime(2026, 12, 15, 21, 0, 10, tzinfo=UTC)
        events, _ = self.engine.claim_pass()
        self.assertEqual([e[2] for e in events], ["2026-12-15T20:30:00Z"])
        self.assertEqual([j["candle"] for j in self.jobs(run_id)], ["2026-12-15T19:30:00Z", "2026-12-15T20:30:00Z"])
        # At 21:06:00Z (> MAX_DECISION_AGE after 21:00Z close), nothing stale is awaited or claimed.
        NOW[0] = datetime(2026, 12, 15, 21, 6, 0, tzinfo=UTC)
        self.assertEqual(self.engine.claim_pass(), ([], []))


# --------------------------------------------------------------------------- Task 4: Walk-forward strategy ranking

class WalkForwardRankingTests(unittest.TestCase):
    def test_fold_boundaries_disjoint_chronological_and_pre_start(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            db = Path(directory) / "wf.sqlite3"
            initialize_database(db)
            # 5 training sessions (Mon-Fri Jul 6-10 2026) + test session Mon Jul 13 2026.
            train_open = BT_OPEN - 9 * DAY
            for offset in range(5):
                seed_bars(db, 1, start=train_open + offset * DAY)
            test_day = BT_OPEN - 2 * DAY
            seed_bars(db, 1, start=test_day)

            req = bt_request(strategy="ai", start=test_day, end=test_day + timedelta(hours=7), train_days=5)
            bars = strategy_picker.training_bars(db, req)
            folds = strategy_picker.walk_forward_folds(bars)
            self.assertEqual(len(folds), 4)  # 5 sessions -> 4 expanding session-aligned folds
            test_cutoff = test_day.strftime("%Y-%m-%dT%H:%M:%SZ")
            prev_test_end = ""
            for fold in folds:
                self.assertGreater(fold["train_bars"], 0)
                self.assertGreater(fold["test_bars"], 0)
                self.assertLess(fold["train_end"], fold["test_start"])
                self.assertLess(fold["test_end"], test_cutoff)
                if prev_test_end:
                    self.assertLess(prev_test_end, fold["test_start"])
                prev_test_end = fold["test_end"]

            # Shorter history (1 session = 390 bars) still rolls multiple chronological folds.
            single_day_folds = strategy_picker.walk_forward_folds(bars[:390])
            self.assertGreaterEqual(len(single_day_folds), 3)
            for fold in single_day_folds:
                self.assertLess(fold["train_end"], fold["test_start"])

    @_mark("slow")
    def test_no_lookahead_and_model_payload_anonymization(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            db = Path(directory) / "wf_noleak.sqlite3"
            initialize_database(db)
            train_open = BT_OPEN - 9 * DAY
            for offset in range(5):
                seed_bars(db, 1, start=train_open + offset * DAY)
            test_day = BT_OPEN - 2 * DAY
            seed_bars(db, 1, start=test_day, scale=1.0)

            req = bt_request(strategy="ai", start=test_day, end=test_day + timedelta(hours=7), train_days=5)
            before = strategy_picker.training_snapshot(db, req)
            self.assertEqual(len(before["walk_forward"]["folds"]), 4)
            self.assertTrue(before["walk_forward"]["ranking"])

            # Drastically alter test day and future bars: walk-forward ranking must be bit-for-bit identical.
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("DELETE FROM webull_bars WHERE minute >= ?", (test_day.strftime("%Y-%m-%dT%H:%M:%SZ"),))
            seed_bars(db, 1, start=test_day, scale=4.0)
            after = strategy_picker.training_snapshot(db, req)
            self.assertEqual(after["walk_forward"], before["walk_forward"])

            # Model payload includes ranked OOS table and anonymized fold bar counts without dates or symbol.
            payload = strategy_picker.model_payload(before, req)
            self.assertIn("walk_forward_ranking", payload)
            self.assertIn("walk_forward_folds", payload)
            self.assertEqual(len(payload["walk_forward_folds"]), 4)
            self.assertTrue(payload["walk_forward_ranking"])
            serialized = json.dumps(payload)
            self.assertNotIn("TEST", serialized)
            self.assertNotIn("2026-07", serialized)

    def test_ranking_order_and_walk_forward_deterministic_fallback(self):
        # Verify _wf_score ordering: higher net return, lower drawdown, stable folds, >= 3 trades wins.
        strong = strategy_picker._wf_score(
            {"return_pct": 3.5, "max_drawdown_pct": 1.0, "cost_drag_pct": 8.0, "trades": 12},
            [1.1, 1.2, 1.2],
        )
        noisy = strategy_picker._wf_score(
            {"return_pct": 3.5, "max_drawdown_pct": 4.0, "cost_drag_pct": 40.0, "trades": 12},
            [6.0, -2.5, 0.0],
        )
        too_few = strategy_picker._wf_score(
            {"return_pct": 10.0, "max_drawdown_pct": 0.1, "cost_drag_pct": 1.0, "trades": 2},
            [5.0, 5.0],
        )
        self.assertGreater(strong, noisy)
        self.assertGreater(noisy, too_few)

        # Fallback prefers walk-forward OOS leader over a different in-sample grid leader.
        snapshot = {
            "features": {"bars": 1200},
            "grid": [
                {"strategy": "orb", "settings": {"orb": {}}, "score": 9.9, "metrics": {"trades": 10, "return_pct": 9.9}},
            ],
            "walk_forward": {
                "folds": [{"fold": 1, "train_bars": 390, "test_bars": 390}, {"fold": 2, "train_bars": 780, "test_bars": 390}],
                "ranking": [
                    {
                        "strategy": "MACD+RSI",
                        "settings": {"macd": {}, "rsi": {}},
                        "score": 2.4,
                        "oos_score": 2.4,
                        "folds_evaluated": 2,
                        "positive_folds": 2,
                        "metrics": {"net_pnl": 240.0, "return_pct": 2.4, "max_drawdown_pct": 0.5, "trades": 8},
                    },
                    {
                        "strategy": "orb",
                        "settings": {"orb": {}},
                        "score": -1.5,
                        "oos_score": -1.5,
                        "folds_evaluated": 2,
                        "positive_folds": 0,
                        "metrics": {"net_pnl": -150.0, "return_pct": -1.5, "max_drawdown_pct": 2.0, "trades": 6},
                    },
                ],
            },
        }
        req = bt_request()
        with patch.object(strategy_picker, "_api_key", return_value=""):
            plan = asyncio.run(strategy_picker.choose_plan(snapshot, req))
        self.assertEqual(plan["source"], "fallback")
        self.assertEqual(plan["primary"], "MACD+RSI")
        self.assertIn("walk-forward", plan["rationale"].lower())
        self.assertEqual(plan["candidates"][0]["out_of_sample"]["net_pnl"], 240.0)


if __name__ == "__main__":
    unittest.main()
