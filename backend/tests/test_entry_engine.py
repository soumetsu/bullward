"""Server-side entry engine: completed candles are claimed by the backend, not the browser. Fake clock and
recorded observations only; no network and no model calls."""
import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from backend import automation_engine as engine, decisions, main, news, paper, paper_automation as pa
from backend.observations import initialize_database, record_observation
from backend.paper import transaction

ENV = {news.KEY_NAME: "", news.ENABLE_NAME: "", "BULLWARD_AI_SUPERVISOR": "", "OPENAI_API_KEY": "",
       "WEBULL_API_KEY": "", "WEBULL_API_SECRET": "", "WEBULL_PAPER_API_KEY": "", "WEBULL_PAPER_API_SECRET": ""}
OPEN = datetime(2026, 12, 15, 15, 40, tzinfo=UTC)        # Tuesday 10:40 ET, regular session
NOW = [datetime(2026, 12, 15, 16, 0, 30, tzinfo=UTC)]     # mutable fake wall clock


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW[0] if tz is None or tz is UTC else NOW[0].astimezone(tz)


def trade(db, price, at, symbol="AAPL"):
    message = {"id": symbol, "price": price, "time": int(at.timestamp() * 1000), "kind": "stock_snapshot"}
    return record_observation(db, message, at)


class EntryEngineTests(unittest.TestCase):
    def setUp(self):
        NOW[0] = datetime(2026, 12, 15, 16, 0, 30, tzinfo=UTC)
        self.directory = TemporaryDirectory(dir=Path.cwd())
        self.db = Path(self.directory.name) / "entries.sqlite3"
        initialize_database(self.db)
        self.env = patch.dict(os.environ, ENV)
        self.env.start()
        news.clear_cache()
        self.clocks = [patch.object(module, "datetime", Clock) for module in (pa, decisions, paper, engine)]
        for clock in self.clocks:
            clock.start()
        # 15:40 .. 15:59 completed minutes, plus a trade inside the forming 16:00 minute.
        for minute in range(20):
            trade(self.db, 100 + (minute % 4), OPEN + timedelta(minutes=minute, seconds=5))
        trade(self.db, 101.5, datetime(2026, 12, 15, 16, 0, 10, tzinfo=UTC))
        self.engine = engine.EntryEngine(self.db, "Webull", decide=self.decide)
        self.asked = []

    def tearDown(self):
        for clock in self.clocks:
            clock.stop()
        news.close()
        news.clear_cache()
        self.env.stop()
        self.directory.cleanup()

    def decide(self, db_path, snapshot_id, image_url=None):
        def ask(snapshot, questions, image=None, context=None):
            self.asked.append(image)
            answers = {decisions.QUESTION_NAME: "wait", "verdict": "accept"}
            return {"answers": [{"type": "choice", "name": q["name"], "choice": answers.get(q["name"],
                                 q["choices"][0]["value"])} for q in questions]}
        return decisions.request_decision(db_path, snapshot_id, ask=ask, image_url=image_url)

    def start(self, started=datetime(2026, 12, 15, 15, 57, 30, tzinfo=UTC), **settings):
        settings = {"mode": "sma", **settings}
        state = pa.start_automation(self.db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book="live", **settings))
        run_id = state["run"]["id"]
        with transaction(self.db) as c:
            c.execute("UPDATE paper_automation_runs SET started_at=? WHERE id=?", (started.isoformat(), run_id))
        return run_id

    def jobs(self, run_id=None):
        with closing(sqlite3.connect(self.db)) as c:
            c.row_factory = sqlite3.Row
            sql = "SELECT * FROM paper_automation_jobs" + (" WHERE run_id=?" if run_id else "") + " ORDER BY candle"
            return [dict(r) for r in c.execute(sql, (run_id,) if run_id else ())]

    def test_claims_each_completed_candle_once_and_never_the_forming_one(self):
        run_id = self.start()
        events, awaiting = self.engine.claim_pass()
        self.assertEqual(awaiting, [])
        self.assertEqual([e[2] for e in events], ["2026-12-15T15:57:00Z", "2026-12-15T15:58:00Z",
                                                  "2026-12-15T15:59:00Z"])
        jobs = self.jobs(run_id)
        self.assertEqual([j["candle"] for j in jobs], [e[2] for e in events])
        # Deterministic SMA finishes inside the claim: no snapshot left waiting for a PNG or a model.
        self.assertTrue(all(j["status"] in ("pending", "no_order", "skipped") for j in jobs), jobs)
        self.assertTrue(all(j["snapshot_id"] for j in jobs))
        self.assertNotIn("2026-12-15T16:00:00Z", [j["candle"] for j in jobs])
        self.assertEqual(self.engine.claim_pass(), ([], []))
        self.assertEqual(len(self.jobs(run_id)), 3)
        # The 16:00 candle is claimed once it has completed.
        NOW[0] = datetime(2026, 12, 15, 16, 1, 2, tzinfo=UTC)
        events, _ = self.engine.claim_pass()
        self.assertEqual([e[2] for e in events], ["2026-12-15T16:00:00Z"])
        self.assertEqual(self.engine.claim_pass(), ([], []))
        self.assertEqual(len(self.jobs(run_id)), 4)

    def test_minute_with_no_data_and_stale_candles_are_not_claimed(self):
        self.start(started=OPEN)
        events, _ = self.engine.claim_pass()
        # Only candles that ended within MAX_DECISION_AGE are traded; older ones are history, never replayed.
        self.assertEqual(events[0][2], "2026-12-15T15:55:00Z")
        self.assertEqual(len(events), 5)

    def test_browser_post_to_a_live_run_is_refused_without_side_effects(self):
        """Prompt 87 (G2/G23, owner-approved): the browser candle route serves Replay only; a stale tab posting
        to a server-driven live run gets 409 and changes nothing."""
        run_id = self.start()
        self.engine.claim_pass()
        before = self.jobs(run_id)
        with patch.object(main.app.state, "feed", type("Feed", (), {"db_path": self.db})(), create=True):
            from backend.tests.test_wave2_automation import asgi
            status, body = asgi("POST", f"/api/paper/automation/{run_id}/candles", {
                "symbol": "AAPL", "timestamp": "2026-12-15T15:58:00Z", "interval": "1m", "book": "live",
                "short": 2, "long": 3})
        self.assertEqual(status, 409, body)
        self.assertEqual(self.jobs(run_id), before)
        with closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM decision_snapshots").fetchone()[0], 3)

    def test_browser_claim_first_then_engine_skips_that_candle(self):
        run_id = self.start()
        request = decisions.SnapshotRequest(symbol="AAPL", timestamp=datetime(2026, 12, 15, 15, 59, tzinfo=UTC))
        pa.claim_candle(self.db, run_id, request, "Webull")
        events, _ = self.engine.claim_pass()
        self.assertEqual([e[2] for e in events], ["2026-12-15T15:57:00Z", "2026-12-15T15:58:00Z"])
        self.assertEqual(len(self.jobs(run_id)), 3)

    def test_stop_halts_new_claims(self):
        run_id = self.start()
        self.engine.claim_pass()
        pa.stop_automation(self.db, run_id)
        NOW[0] = datetime(2026, 12, 15, 16, 1, 2, tzinfo=UTC)
        self.assertEqual(self.engine.claim_pass(), ([], []))
        self.assertEqual(len(self.jobs(run_id)), 3)
        self.assertEqual(engine.automation_symbols(self.db), set())

    def test_restart_resumes_enabled_live_runs(self):
        run_id = self.start()
        self.engine.claim_pass()
        with transaction(self.db) as c:   # a candle was mid-analysis when the process died
            c.execute("UPDATE paper_automation_jobs SET status='analyzing' WHERE candle='2026-12-15T15:59:00Z'")
        pa.stop_previous_runs(self.db)     # main.py lifespan startup
        state = pa.automation_state(self.db, run_id)
        self.assertEqual(state["run"]["enabled"], 1)
        interrupted = [j for j in self.jobs(run_id) if j["candle"] == "2026-12-15T15:59:00Z"][0]
        self.assertEqual(interrupted["status"], "skipped")
        self.assertIn("Backend restarted", interrupted["reason"])
        self.assertEqual(pa.active_run(self.db, "live")["run"]["id"], run_id)
        fresh = engine.EntryEngine(self.db, "Webull", decide=self.decide)   # new process, no memory
        NOW[0] = datetime(2026, 12, 15, 16, 1, 2, tzinfo=UTC)
        events, _ = fresh.claim_pass()
        self.assertEqual([e[2] for e in events], ["2026-12-15T16:00:00Z"])
        self.assertEqual(len(self.jobs(run_id)), 4)

    def test_openai_run_is_analyzed_with_structured_facts_and_no_png(self):
        run_id = self.start(mode="openai")
        events, awaiting = self.engine.claim_pass()
        self.assertEqual({e[3] for e in events}, {"awaiting_capture", "no_order"})
        self.assertEqual(len(awaiting), 1)
        self.assertEqual(self.engine.claim_pass()[0], [])            # claims stay idempotent
        for job in awaiting:
            self.engine.analyze(job["run_id"], job["id"])
        jobs = self.jobs(run_id)
        self.assertEqual({j["status"] for j in jobs}, {"no_order"}, jobs)
        self.assertEqual(sum(bool(j["decision_id"]) for j in jobs), 1)
        self.assertEqual(set(self.asked), {None})                   # no image ever reached the provider
        with closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM decision_captures").fetchone()[0], 0)
            decision = json.loads(c.execute("SELECT decision_json FROM decisions").fetchone()[0])
        self.assertIsNone(decision["capture"])
        self.assertEqual(decision["status"], "valid")
        self.assertEqual(self.engine.claim_pass(), ([], []))

    def test_capture_error_from_browser_still_skips(self):
        run_id = self.start(mode="openai")
        _, awaiting = self.engine.claim_pass()
        job = awaiting[0]
        result = pa.analyze_candle(self.db, run_id, job["id"], pa.AutomationAnalysis(capture_error="PNG failed."),
                                   self.decide)
        self.assertEqual((result["status"], result["reason"]), ("skipped", "PNG failed."))
        self.assertEqual(self.asked, [])

    def test_async_loop_claims_and_analyzes_then_stops_with_the_run(self):
        run_id = self.start(mode="openai")

        async def drive():
            task = asyncio.create_task(self.engine.run(interval=0.01))
            for _ in range(500):
                await asyncio.sleep(0.01)
                if all(j["status"] == "no_order" for j in self.jobs(run_id)) and len(self.jobs(run_id)) == 3:
                    break
            pa.stop_automation(self.db, run_id)
            NOW[0] = datetime(2026, 12, 15, 16, 1, 2, tzinfo=UTC)
            await asyncio.sleep(0.1)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        asyncio.run(drive())
        jobs = self.jobs(run_id)
        self.assertEqual(len(jobs), 3)
        self.assertEqual({j["status"] for j in jobs}, {"no_order"})
        self.assertEqual(len(self.asked), 1)                         # analyst only; text-mode wait skips reviewer (93B)


if __name__ == "__main__":
    unittest.main()
