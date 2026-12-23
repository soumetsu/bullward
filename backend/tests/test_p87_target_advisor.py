"""Prompt 87 A (T21): the profit-target advisor prices option positions held at Webull. Mocked quotes, no network."""
import asyncio
from datetime import timedelta
import json
import threading
import unittest
from unittest.mock import patch

from backend import option_chain, paper_automation as pa, risk, target_advisor
from backend.paper import transaction
from backend.tests.test_strategy_selection import FakeResult
from backend.tests.test_wave2_automation import CLOCK, Case

CODE = "AAPL270115C00100000"


def quote(bid=2.40, ask=2.44, **changes):
    return {"bid": bid, "ask": ask, "quote_time_ms": int(CLOCK.timestamp() * 1000), "delayed": False, "delay": 0,
            "source": "Schwab", **changes}


class WebullOptionTargetTests(Case):
    def setUp(self):
        super().setUp()
        self.run_id = self.start(mode="sma")["run"]["id"]
        plan = risk.build_exit_plan(2.00, stop_distance=0.50, take_profit=3.00)
        with transaction(self.db) as c:
            pa._insert_position(c, pa._run(c, self.run_id), {"id": None, "symbol": "AAPL"}, code=CODE,
                                instrument="option", venue="webull", quantity=2, entry_price=2.00, plan=plan, sizing={},
                                gates={"ok": True, "reasons": []}, opened_at=CLOCK.isoformat())
            c.execute("UPDATE automation_positions SET status='open'")
            c.execute("UPDATE automation_run_settings SET ai_review=1")
        self.position = self.rows("SELECT * FROM automation_positions")[0]
        self.reads, self.payloads = [], []

    def quotes(self, *answers):
        queue = list(answers)

        def fetch(db, codes, source=None):
            self.reads.append(list(codes))
            # A network read must never run while a write lock is held.
            with transaction(self.db):
                pass
            answer = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(answer, Exception):
                raise answer
            return {CODE: answer} if answer else {}
        return patch.object(option_chain, "quotes", fetch)

    async def ask(self, task, *, instructions, payload, schema, timeout=None):
        self.payloads.append(payload)
        return FakeResult(schema(action="adjust", proposed_target=2.80, rationale="Momentum is fading."))

    def review(self):
        return asyncio.run(target_advisor.review_position(self.db, self.position["id"], ask=self.ask, now=CLOCK))

    def test_review_uses_the_live_bid_and_a_new_quote_after_the_reply(self):
        with self.quotes(quote(), quote(bid=2.50, ask=2.54)):
            outcome = self.review()
        self.assertTrue(outcome["applied"], outcome)
        self.assertEqual((self.payloads[0]["current_price"], len(self.reads)), (2.40, 2))
        self.assertAlmostEqual(self.payloads[0]["spread_pct"], 0.04 / 2.42 * 100, places=3)
        plan = json.loads(self.rows("SELECT exit_plan FROM automation_positions")[0]["exit_plan"])
        self.assertEqual((plan["take_profit"], plan["stop_loss"]), (outcome["new_target"], 1.5))

    def test_delayed_stale_or_missing_quotes_change_nothing_and_cost_no_model_call(self):
        old = int((CLOCK - timedelta(minutes=5)).timestamp() * 1000)
        for bad in (None, quote(delayed=True), quote(quote_time_ms=old), quote(bid=0), RuntimeError("down")):
            with self.subTest(bad=bad), self.quotes(bad):
                self.assertEqual(self.review()["code"], "not_eligible")
        self.assertEqual(self.payloads, [])

    def test_a_quote_lost_after_the_reply_leaves_the_target_alone(self):
        with self.quotes(quote(), None):
            self.assertEqual(self.review()["code"], "no_executable_price")
        self.assertEqual(self.rows("SELECT exit_plan FROM automation_positions")[0]["exit_plan"], self.position["exit_plan"])

    def drive(self, supervisor, *moments):
        """One claim pass per moment: due() on the pass itself, everything it schedules in the background."""
        async def go():
            for moment in moments:
                due = supervisor.due(self.db, moment)
                supervisor.schedule(self.db, due)
                await asyncio.gather(*supervisor.tasks)
        with patch.object(target_advisor, "_now", lambda now=None: now or CLOCK):
            asyncio.run(go())

    def test_discovery_and_review_read_two_quotes_and_an_unchanged_one_asks_no_model(self):
        supervisor = target_advisor.TargetSupervisor(ask=self.ask)
        with self.quotes(quote()):
            self.drive(supervisor, CLOCK, CLOCK + timedelta(seconds=20))
            self.assertEqual((len(self.reads), len(self.payloads)), (2, 1))      # before the model and after its reply
            plan = json.loads(self.rows("SELECT exit_plan FROM automation_positions")[0]["exit_plan"])
            self.assertLess(plan["take_profit"], 3.0)
        with self.quotes(quote()), patch.object(target_advisor, "_position_context", side_effect=lambda *a, **k: dict(
                payload={}, fingerprint=supervisor.state[self.position["id"]]["fp"])):
            self.drive(supervisor, CLOCK + timedelta(hours=1))
        self.assertEqual((len(self.reads), len(self.payloads)), (3, 1))

    def test_a_missing_quote_is_asked_for_again_after_the_quote_interval_only(self):
        supervisor = target_advisor.TargetSupervisor(ask=self.ask)
        with self.quotes(None):
            self.drive(supervisor, CLOCK, CLOCK + timedelta(seconds=20), CLOCK + target_advisor.QUOTE_INTERVAL)
        self.assertEqual((len(self.reads), self.payloads), (2, []))

    def test_a_position_with_nothing_to_adjust_reads_no_quote(self):
        with transaction(self.db) as c:
            plan = dict(json.loads(self.position["exit_plan"]), take_profit=None)
            c.execute("UPDATE automation_positions SET exit_plan=?", (json.dumps(plan),))
        with self.quotes(quote()):
            self.drive(target_advisor.TargetSupervisor(ask=self.ask), CLOCK)
        self.assertEqual(self.reads, [])

    def test_a_held_quote_leaves_the_next_claim_pass_free(self):
        supervisor, release, started = target_advisor.TargetSupervisor(ask=self.ask), threading.Event(), threading.Event()

        def held(db, codes, source=None):
            started.set()
            release.wait(10)
            return {}

        async def go():
            due = await asyncio.wait_for(asyncio.to_thread(supervisor.due, self.db, CLOCK), 2)
            supervisor.schedule(self.db, due)
            await asyncio.to_thread(started.wait, 5)
            again = await asyncio.wait_for(asyncio.to_thread(supervisor.due, self.db, CLOCK + timedelta(hours=1)), 2)
            pending = len(supervisor.tasks)
            release.set()
            await asyncio.gather(*supervisor.tasks)
            return due, again, pending
        try:
            with patch.object(option_chain, "quotes", held):
                due, again, pending = asyncio.run(go())
        finally:
            release.set()
        self.assertEqual(([item[0] for item in due], again, pending), ([self.position["id"]], [], 1))


if __name__ == "__main__":
    unittest.main()
