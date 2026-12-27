"""Prompt 87 NW: the held-position news watch (backend/news_watch.py) and its one effect, the event_tighten stop.
Temporary databases, a fake news fetch and mocked model transports; no network."""
import asyncio
from contextlib import closing
from datetime import datetime, timedelta
import json
import os
import re
import sqlite3
import threading
import unittest
from unittest.mock import patch

import httpx2 as httpx

from backend import ai_router, exits, news, news_store, news_watch, paper_automation as pa, replay_soak
from backend.paper import transaction
from backend.tests.test_ai_router import Providers, chat_completion
from backend.tests.test_backtest_wave7 import request as backtest_request, run_with_votes, synthetic
from backend.tests.test_exit_engine import ProfileCase, custom, profile_state
from backend.tests.test_wave2_automation import CLOCK, trade

MATERIAL = {"material": True, "reason": "earnings", "horizon": "intraday", "effect": "adverse"}
GOOD = {**MATERIAL, "effect": "favorable"}
QUIET = {"material": False, "reason": "none", "horizon": "none", "effect": "unclear"}
SECRETS = {"DEEPSEEK_API_KEY": "sk-deepseek-SECRET-4242", "OPENAI_API_KEY": "sk-openai-SECRET-1717",
           "OPEN_API_KEY": "", news.KEY_NAME: "massive-SECRET-99", news_watch.ENABLE_NAME: "",
           "BULLWARD_AI_DAILY_CAP_USD": "", "BULLWARD_AI_PRICES": "", "BULLWARD_DEEPSEEK_MODEL_FAST": ""}


def headline(identifier, title="AAPL cuts its outlook", *, ticker="AAPL", at=CLOCK - timedelta(minutes=1)):
    return {"id": identifier, "title": title, "publisher": "Wire", "published_utc": at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "tickers": [ticker], "keywords": [], "insights": [], "macro": False, "description": "", "url": ""}


def seed(symbol="AAPL", *, side="long", at=CLOCK, published=CLOCK - timedelta(minutes=1), **changes):
    """Replace what the watch knows about one symbol and side with a single verdict given at ``at``."""
    verdict = {**MATERIAL, **changes}
    acts = verdict["material"] and verdict["effect"] != "favorable"
    news_watch._verdicts[symbol, side] = ({
        **verdict, "provider": "deepseek", "ids": frozenset({"seed"}), "published": published.timestamp(),
        "newest": published.timestamp(), "checked_at": at,
        "acts": (at, at + timedelta(seconds=news_watch.ACT_SECONDS)) if acts else None},)


class WatchCase(ProfileCase):
    def setUp(self):
        super().setUp()
        self.secrets = patch.dict(os.environ, SECRETS)
        self.secrets.start()
        ai_router.configure(self.db)
        self.providers = Providers()
        ai_router.install_transport(httpx.MockTransport(self.providers))
        news.install_openai_transport(httpx.MockTransport(self.providers))
        news_watch.clear()
        self.items, self.fetched, self.lookbacks = [headline("n1")], [], set()
        self.fetching = patch.object(news, "fetch_news", self.fetch)
        self.fetching.start()

    def tearDown(self):
        self.fetching.stop()
        news_watch.clear()
        ai_router.install_transport(None)
        news.install_openai_transport(None)
        ai_router.reset_state()
        ai_router.configure(None)
        self.secrets.stop()
        super().tearDown()

    async def fetch(self, ticker=None, *, limit=8, lookback=news.LOOKBACK):
        self.fetched.append(ticker)
        self.lookbacks.add(lookback)
        items = sorted((i for i in self.items if ticker and ticker in i["tickers"]),   # like Massive: the newest few
                       key=lambda i: i["published_utc"], reverse=True)[:limit]
        return {"status": "ok" if items else "empty", "scope": "ticker" if ticker else "market", "ticker": ticker,
                "items": items, "fetched_at": None, "error": None}

    def check(self, minutes=0, *replies):
        self.providers.deepseek += [r if isinstance(r, (httpx.Response, Exception)) else chat_completion(json.dumps(r))
                                    for r in replies]
        return asyncio.run(news_watch.check(self.db, now=CLOCK + timedelta(minutes=minutes)))

    def calls(self):
        return len(self.providers.calls("api.deepseek.com", "/chat/completions"))

    def swing(self, **changes):
        return custom(horizon="swing", stop_atr=2.5, event_exit="tighten", event_tighten_atr=1.0, **changes)

    def hold(self, opened=CLOCK - timedelta(minutes=5), **changes):
        self.base, self.opened = CLOCK - timedelta(minutes=5), opened
        return self.managed(self.swing(**changes), opened=opened)

    def hold_too(self, opened, **changes):
        """The same position in a second (stopped) run, opened at another time."""
        with transaction(self.db) as c:
            for table, key, update in (("paper_automation_runs", "id", {"id": "run2", "enabled": 0}),
                                       ("automation_run_settings", "run", {"run": "run2"}),
                                       ("automation_positions", "run", {"run": "run2", "id": "second",
                                                                        "opened_at": opened.isoformat(), **changes})):
                row = {**dict(c.execute(f"SELECT * FROM {table} ORDER BY rowid LIMIT 1").fetchone()), **update}
                c.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                          tuple(row.values()))

    def acts(self, minutes=0, side="long", opened=None):
        return news_watch.material("AAPL", CLOCK + timedelta(minutes=minutes), side,
                                   (opened or self.opened).isoformat())

    def event(self, position="", now=CLOCK):
        """The event state the exit engine sees for one position."""
        row = next(r for r in self.rows("SELECT * FROM automation_positions") if position in ("", r["id"]))
        with pa._reader(self.db) as reader:
            return pa._profile_context(reader, row, json.loads(row["exit_state"]), now)["event"]

    def asked(self):
        """The headline texts of every model request so far."""
        return [json.loads(json.loads(r.content)["messages"][1]["content"])["headlines"]
                for r in self.providers.calls("api.deepseek.com", "/chat/completions")]

    def bar(self, minute, price):
        """One completed 1-minute bar at ``price``, then an exit pass after it."""
        trade(self.db, "AAPL", price, self.base + timedelta(minutes=minute, seconds=30))
        events = pa.monitor_exits(self.db, now=self.base + timedelta(minutes=minute + 1, seconds=5))
        self.assertNotIn("error", [event[1] for event in events])
        state = self.pos()["exit_state"]["state"]
        return state["stop"], state["stop_reason"]


class TightenTests(WatchCase):
    def test_material_verdict_tightens_the_stop_and_never_loosens_it(self):
        self.hold()
        self.assertEqual(self.check(0, MATERIAL), ["AAPL"])
        self.assertTrue(self.acts())
        self.assertEqual(self.pos()["exit_state"]["state"]["stop"], 97.5)
        self.base = CLOCK                                          # bars from here on follow the verdict
        self.assertEqual(self.bar(0, 101.0), (100.0, "event_tighten"))
        self.assertEqual(self.bar(1, 100.4), (100.0, "event_tighten"))       # 99.4 would be looser
        self.assertEqual(self.bar(2, 102.0), (101.0, "event_tighten"))
        self.assertEqual(self.sells(), [])                         # news alone routes nothing

    def test_one_headline_tightens_for_thirty_minutes_and_then_the_normal_exits_continue(self):
        self.hold(trail_atr=3.0)
        self.check(0, MATERIAL)
        self.base = CLOCK
        self.assertEqual(self.bar(0, 101.0), (100.0, "event_tighten"))
        self.assertEqual(self.bar(28, 102.0), (101.0, "event_tighten"))      # 11:29:05 ET
        for minutes in (30, 60, 120, 240):                         # the same headline, all day
            self.check(minutes)
        self.assertEqual(self.bar(30, 103.5), (101.0, "event_tighten"))      # it would have been 102.5
        self.assertEqual(self.bar(31, 105.0), (102.0, "trailing_stop"))      # the profile's own 3 ATR trail
        self.assertEqual((self.calls(), self.sells()), (1, []))
        trade(self.db, "AAPL", 101.9, CLOCK + timedelta(minutes=33))
        pa.monitor_exits(self.db, now=CLOCK + timedelta(minutes=33, seconds=1))
        self.assertEqual(len(self.sells()), 1)                     # the stop itself still works

    def test_no_expired_or_quiet_verdict_and_no_other_profile_moves_the_stop(self):
        run_id, _ = self.hold()
        self.assertEqual(self.bar(0, 101.0), (97.5, "stop_loss"))            # no verdict at all
        seed(at=CLOCK - timedelta(seconds=news_watch.ACT_SECONDS + 300))
        self.assertEqual(self.bar(1, 101.0)[0], 97.5)                        # expired
        seed(material=False, at=self.base)
        self.assertEqual(self.bar(2, 101.0)[0], 97.5)                        # not material
        with patch.object(exits, "event_state", wraps=exits.event_state) as state:
            self.bar(3, 101.0)
        self.assertFalse(any(call.args[3] for call in state.call_args_list))
        seed(at=self.base)
        with transaction(self.db) as c:
            data = profile_state(custom(event_exit="none", stop_atr=2.5))
            c.execute("UPDATE automation_positions SET exit_state=? WHERE run=?", (json.dumps(data), run_id))
        self.assertEqual(self.bar(4, 101.0)[0], 97.5)                        # the profile does not react to events

    def test_material_good_news_leaves_the_stop_alone(self):
        self.hold()
        self.check(0, GOOD)
        self.assertFalse(self.acts())
        self.base = CLOCK
        self.assertEqual(self.bar(0, 101.0), (97.5, "stop_loss"))
        seed(effect="unclear")                                     # the same headlines, but nobody can tell
        self.assertEqual(self.bar(1, 101.0), (100.0, "event_tighten"))

    def test_a_verdict_counts_only_for_the_side_it_was_judged_for(self):
        self.hold()
        seed(side="short")
        self.assertEqual((self.acts(), self.acts(side="short")), (False, True))
        seed(side="short", effect="favorable")
        seed(side="long")
        self.assertEqual((self.acts(), self.acts(side="short")), (True, False))

    def test_a_short_stock_state_is_judged_and_tightened_as_short(self):
        self.hold()
        data = self.pos()["exit_state"]
        data["state"].update(side="short", stop=102.5)
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET exit_state=?", (json.dumps(data),))
        self.check(0, MATERIAL)
        body = json.loads(self.providers.calls("api.deepseek.com", "/chat/completions")[0].content)
        self.assertEqual(json.loads(body["messages"][1]["content"])["side"], "short")
        self.assertEqual(self.event(), "tighten")
        state = exits.ExitState.from_dict(data["state"])
        _, after = exits.step(self.swing(), state, dict(open=100, high=100.2, low=99.8, close=100),
                              {"atr": 1.0, "event": "tighten"})
        self.assertEqual((after.stop, after.stop_reason), (101.0, "event_tighten"))    # down, toward price

    def test_a_verdict_reaches_stopped_runs_but_no_news_off_or_replay_run(self):
        run_id, _ = self.hold()
        seed()
        self.assertEqual(self.event(), "tighten")
        with transaction(self.db) as c:                            # stopped: the exit engine still manages it
            c.execute("UPDATE paper_automation_runs SET enabled=0 WHERE id=?", (run_id,))
        self.assertEqual(self.event(), "tighten")
        for sql in ("UPDATE automation_run_settings SET ignore_news={} WHERE run=?",
                    "UPDATE paper_automation_runs SET replay_start={} WHERE id=?"):
            for value, expected in (("1", "none"), ("NULL" if "replay" in sql else "0", "tighten")):
                with transaction(self.db) as c:
                    c.execute(sql.format(value), (run_id,))
                self.assertEqual(self.event(), expected, sql)

    def test_the_run_is_looked_up_only_while_a_verdict_acts(self):
        self.hold()
        with patch.object(news_watch, "covers", return_value=True) as covers:
            for given in ({"material": False}, {"effect": "favorable"}, {"side": "short"},
                          {"at": CLOCK - timedelta(hours=1)}, {"published": CLOCK - timedelta(hours=1)}):
                news_watch.clear()
                seed(**given)
                self.assertEqual(self.event(), "none", given)
            news_watch.clear()
            self.assertEqual(self.event(), "none")
            covers.assert_not_called()
            seed()
            self.assertEqual(self.event(), "tighten")
            covers.assert_called_once()

    def test_the_acting_window_is_exact_and_rejects_verdicts_from_the_future(self):
        self.hold()
        seed()
        self.assertEqual(news_watch.ACT_SECONDS, 1800)
        self.assertTrue(news_watch.material("aapl", CLOCK, "long", self.opened.isoformat()))
        self.assertEqual([self.acts(m) for m in (-1 / 60, 0, 30, 30 + 1 / 60)], [False, True, True, False])
        self.assertFalse(news_watch.material("MSFT", CLOCK, "long", self.opened.isoformat()))


class OpenTimeTests(WatchCase):
    """A position is tightened only by headlines published after it was opened."""

    def test_news_from_before_the_entry_is_neither_judged_nor_acted_on(self):
        self.hold()
        self.items = [headline("before", at=self.opened - timedelta(minutes=1))]
        self.assertEqual((self.check(0), self.calls()), (["AAPL"], 0))
        self.items.append(headline("after", "AAPL recalls a product", at=self.opened))
        self.check(2, MATERIAL)
        [text] = self.asked()
        self.assertIn("recalls", text)
        self.assertNotIn("cuts its outlook", text)
        self.assertTrue(self.acts(2))

    def test_each_of_several_runs_uses_its_own_open_time(self):
        self.hold(opened=CLOCK - timedelta(minutes=60))
        self.hold_too(CLOCK - timedelta(minutes=10))
        self.items = [headline("n1", at=CLOCK - timedelta(minutes=30))]
        self.check(0, MATERIAL)
        first = self.rows("SELECT id FROM automation_positions WHERE id != 'second'")[0]["id"]
        self.assertEqual((self.event(first), self.event("second")), ("tighten", "none"))
        self.items.append(headline("n2", at=CLOCK + timedelta(minutes=30)))
        self.check(31, MATERIAL)
        at = CLOCK + timedelta(minutes=31)
        self.assertEqual((self.event(first, at), self.event("second", at)), ("tighten", "tighten"))

    def test_headlines_on_either_side_of_an_entry_are_judged_separately(self):
        self.hold(opened=CLOCK - timedelta(minutes=60))
        self.hold_too(CLOCK - timedelta(minutes=10))
        self.items = [headline("old", "AAPL sued", at=CLOCK - timedelta(minutes=30)),
                      headline("new", "AAPL opens a store", at=CLOCK - timedelta(minutes=5))]
        self.check(0, QUIET, MATERIAL)                             # newest first: the store, then the lawsuit
        self.assertEqual(["sued" in text for text in self.asked()], [False, True])
        first = self.rows("SELECT id FROM automation_positions WHERE id != 'second'")[0]["id"]
        self.assertEqual((self.event(first), self.event("second")), ("tighten", "none"))
        self.check(10)
        self.assertEqual(self.calls(), 2)

    def test_adding_to_a_position_does_not_reset_its_open_time(self):
        self.hold(opened=CLOCK - timedelta(minutes=60))
        self.items = [headline("n1", at=CLOCK - timedelta(minutes=30))]
        with transaction(self.db) as c:
            c.execute("""INSERT INTO tickets (id, book, code, side, qty, price, status)
                         VALUES ('t1', 'live', 'AAPL', 'BUY', 20, '100', 'submitted')""")
            c.execute("UPDATE automation_positions SET venue='webull', entry_ref='t1', sizing=?",
                      (json.dumps({"entry_filled_qty": 10, "entry_reported_average": "100"}),))
            pa.reconcile_entry_fill(c, {"ref": "t1", "side": "BUY", "status": "filled", "filled_qty": "20",
                                        "price": "100", "filled_at": (CLOCK - timedelta(minutes=2)).isoformat()})
        self.assertEqual((self.pos()["quantity"], self.pos()["opened_at"]), (20, self.opened.isoformat()))
        self.check(0, MATERIAL)
        self.assertEqual(self.event(), "tighten")


class JudgeTests(WatchCase):
    def test_each_headline_is_judged_once_and_only_new_ones_are_sent(self):
        self.hold()
        self.check(0, MATERIAL)
        self.items.append(headline("n2", "AAPL settles", at=CLOCK + timedelta(minutes=3)))
        self.check(4)                                   # new, but inside MIN_JUDGE_SECONDS
        self.assertEqual(self.calls(), 1)
        self.check(7, QUIET)
        self.assertEqual(["cuts its outlook" in text for text in self.asked()], [True, False])
        for minutes in range(12, 300, 12):              # nothing new for the rest of the day
            self.check(minutes)
        self.assertEqual(self.calls(), 2)

    def test_other_news_never_cuts_an_active_window_and_new_bad_news_starts_another(self):
        self.hold()
        self.check(0, MATERIAL)
        for minutes, reply in ((6, QUIET), (12, GOOD)):
            self.items.append(headline(f"n{minutes}", at=CLOCK + timedelta(minutes=minutes - 1)))
            self.check(minutes, reply)
        self.assertEqual([self.acts(m) for m in (6, 12, 30, 31)], [True, True, True, False])
        self.items.append(headline("n40", at=CLOCK + timedelta(minutes=39)))
        self.check(40, {**MATERIAL, "effect": "unclear"})
        self.assertEqual([self.acts(m) for m in (39, 40, 70, 71)], [False, True, True, False])
        self.assertEqual(self.calls(), 4)

    def test_a_verdict_before_the_open_acts_from_the_open(self):
        self.hold(opened=CLOCK - timedelta(days=1))
        self.items = [headline("night", at=CLOCK - timedelta(hours=8))]
        self.assertEqual(self.check(-119, MATERIAL), ["AAPL"])                         # 09:01 ET
        self.assertEqual([self.acts(m) for m in (-119, -91, -90, -60, -59)], [False, False, True, True, False])

    def test_a_slow_answer_acts_from_when_it_arrives(self):
        self.hold(opened=CLOCK - timedelta(days=1))
        closing = CLOCK + timedelta(hours=5)                       # 16:00 ET
        opening = CLOCK - timedelta(minutes=90) + timedelta(days=1)
        for asked, delay, starts in ((CLOCK, 30, CLOCK + timedelta(seconds=30)),
                                     (closing - timedelta(seconds=10), 30, opening)):   # too late for today
            news_watch.clear()
            moment = [asked]

            class Moving(datetime):
                @classmethod
                def now(cls, tz=None):
                    return moment[0]

            async def slow(*_args, **_kwargs):
                moment[0] += timedelta(seconds=delay)
                return ai_router.AIResult(news_watch.HeldVerdict(**MATERIAL), "deepseek", None, False, None, 0.0)

            with patch.object(news_watch, "datetime", Moving), patch.object(ai_router, "ask_json", slow):
                asyncio.run(news_watch.check(self.db))
            [verdict] = news_watch._verdicts["AAPL", "long"]
            self.assertEqual(verdict["acts"], (starts, starts + timedelta(minutes=30)))

    def test_passes_longer_than_the_pause_change_neither_the_window_nor_the_calls(self):
        self.hold()
        self.check(0, MATERIAL)
        step = (news_watch.WATCH_SECONDS + 150) / 60    # 20 symbols, 4 at a time, both providers timing out
        for index in range(1, 40):
            self.assertEqual(self.acts(index * step), index * step <= 30, index)
            self.check(index * step)
        self.assertEqual(self.calls(), 1)

    def test_headlines_that_do_not_fit_one_request_are_judged_in_the_next(self):
        self.hold()
        self.items = [headline(f"n{i}", f"story{i} " + "x" * 190, at=CLOCK - timedelta(seconds=10 * i))
                      for i in range(8)]
        for minutes, replies in ((0, [QUIET]), (6, [QUIET]), (12, [])):
            self.check(minutes, *replies)
        sent = [re.findall(r"story(\d)", text) for text in self.asked()]
        self.assertEqual(sum(sent, []), [str(i) for i in range(8)])           # newest first, each exactly once
        self.assertEqual([len(batch) for batch in sent], [4, 4])

    def test_old_headlines_and_verdicts_are_forgotten_after_the_next_close(self):
        self.hold(opened=CLOCK - timedelta(days=1))
        self.check(0, MATERIAL)
        self.check(24 * 60 - 119)                       # 09:01 ET the next day: before yesterday's close
        self.assertEqual((self.calls(), news_watch._verdicts), (1, {}))

    def test_effect_is_clamped_to_the_three_known_values(self):
        for value, expected in (("adverse",) * 2, ("favorable",) * 2, ("unclear",) * 2, ("bullish", "unclear"),
                                (None, "unclear"), (["adverse"], "unclear")):
            self.assertEqual(news_watch.HeldVerdict.model_validate_json(
                json.dumps({**MATERIAL, "effect": value})).effect, expected)
        missing = {k: v for k, v in MATERIAL.items() if k != "effect"}
        self.assertEqual(news_watch.HeldVerdict.model_validate(missing).effect, "unclear")
        self.assertIn("effect", news_watch.HeldVerdict.model_json_schema()["required"])     # the model is asked for it

    def test_a_new_side_is_judged_again_on_the_same_headlines(self):
        run_id, _ = self.hold()
        self.check(0, GOOD)
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET instrument='option', code='AAPL261218P00100000' WHERE run=?",
                      (run_id,))
        self.assertEqual([p["side"] for p in news_watch.held(self.db)["AAPL"]], ["short"])
        self.check(1, MATERIAL)
        self.assertEqual((self.calls(), self.acts(1), self.acts(1, "short")), (2, False, True))

    def test_failed_invalid_and_capped_calls_are_retried_until_a_valid_verdict(self):
        self.hold()
        ai_router.update_settings(task="held_news", fallback="none")
        self.check(0, {"material": "perhaps", "reason": "x", "horizon": "y"})          # invalid
        self.check(4)                                                                  # too soon for a retry
        self.assertEqual(self.calls(), 1)
        self.check(5, httpx.Response(500, json={}))                                    # provider down
        ai_router.reset_state()
        ai_router.update_settings(daily_cap_usd=0)
        self.check(10)                                                                 # capped: no request at all
        self.assertEqual((self.calls(), news_watch._verdicts, self.acts(10)), (2, {}, False))
        [capped] = self.rows("SELECT * FROM ai_usage_daily WHERE provider='none' AND task='held_news'")
        self.assertEqual(capped["errors"], 1)
        ai_router.update_settings(daily_cap_usd=5)
        self.check(15, MATERIAL)
        self.check(20)
        self.assertEqual(self.calls(), 3)
        self.assertEqual([self.acts(m) for m in (14, 15, 45, 46)], [False, True, True, False])
        self.assertEqual(self.rows("SELECT * FROM paper_orders"), [])

    def test_a_failed_call_leaves_an_active_window_alone(self):
        self.hold()
        ai_router.update_settings(task="held_news", fallback="none")
        self.check(0, MATERIAL)
        self.items.append(headline("n2", at=CLOCK + timedelta(minutes=5)))
        self.check(6, httpx.Response(500, json={}))
        self.assertEqual((self.calls(), self.acts(30), self.acts(31)), (2, True, False))

    def test_openai_fallback_uses_the_decisions_judge(self):
        self.hold()
        core = [("material", "yes"), ("reason", "earnings"), ("horizon", "intraday")]
        for given, expected in (([("effect", "favorable")], "favorable"), ([("effect", "great")], "unclear"),
                                ([], "unclear")):
            news_watch.clear()
            ai_router.reset_state()
            answers = [{"type": "choice", "name": n, "choice": c} for n, c in core + given]
            self.providers.openai.append(httpx.Response(200, json={
                "answers": answers, "usage": {"input_tokens": 9, "output_tokens": 3}}))
            self.check(0, httpx.Response(500, json={}))
            status = news_watch.status("AAPL", "long", self.opened.isoformat(), CLOCK)
            self.assertEqual((status["provider"], status["effect"]), ("openai", expected))
        requests = self.providers.calls("api.openai.com")
        self.assertEqual({r.url.path for r in requests}, {news.OPENAI_DECISIONS_PATH})
        body = json.loads(requests[0].content)
        self.assertEqual([q["name"] for q in body["questions"]], ["material", "reason", "horizon", "effect"])
        self.assertEqual(body["input"][0]["content"][0]["data"]["side"], "long")
        self.assertEqual(len(news._relevance_questions()), 3)        # the entry check is unchanged

    def test_task_registration_and_accounting(self):
        spec = ai_router.TASKS["held_news"]
        self.assertEqual((spec.label, spec.provider, spec.fallback, spec.timeout, spec.max_tokens, spec.deepseek_tier),
                         ("Held-position news watch", "deepseek", "openai", 15.0, 150, "fast"))
        self.assertIn("held_news", [task["task"] for task in ai_router.task_settings()["tasks"]])
        self.hold()
        self.check(0, QUIET)
        [row] = self.rows("SELECT * FROM ai_usage_daily WHERE task='held_news'")
        self.assertEqual((row["provider"], row["calls"]), ("deepseek", 1))
        self.assertGreater(row["est_cost_usd"], 0)

    def test_payload_holds_only_symbol_side_horizon_interval_and_headlines(self):
        run_id, row = self.hold()
        self.check(0, MATERIAL)
        body = self.providers.calls("api.deepseek.com", "/chat/completions")[0].content.decode()
        payload = json.loads(json.loads(body)["messages"][1]["content"])
        self.assertEqual({k: v for k, v in payload.items() if k != "headlines"},
                         {"symbol": "AAPL", "side": "long", "horizon": "swing", "interval": "1m"})
        self.assertIn("AAPL cuts its outlook", payload["headlines"])
        self.assertLessEqual(len(payload["headlines"]), 900)
        self.assertEqual(ai_router.outbound(payload), payload)       # nothing in it is an identifier
        for private in (run_id, row["id"], '"book"', "quantity", "entry_price", "pnl", *SECRETS.values()):
            if private:
                self.assertNotIn(private, body)


class WaitingTests(WatchCase):
    """Headlines that were seen but not judged are remembered, whatever the news request returns later (NW-4)."""

    def later(self, minute, *replies):
        """A pass at a time when the providers' circuit breakers, which use the real clock, have closed again."""
        ai_router.reset_state()
        return self.check(minute, *replies)

    def fail_both(self, minute):
        self.providers.openai.append(httpx.Response(500))
        self.later(minute, httpx.Response(500))
        self.assertEqual((self.providers.deepseek, self.providers.openai), ([], []))

    def burst(self, minute, count=8, title="AAPL item", **changes):
        """Headlines that push everything older out of the news request."""
        self.items += [{**headline(f"m{minute}-{n}", f"{title} {minute}-{n}",
                                   at=CLOCK + timedelta(minutes=minute, seconds=-n - 1)), **changes}
                       for n in range(count)]

    def waiting(self, side="long"):
        return set(news_watch._waiting.get(("AAPL", side), ()))

    def test_a_bad_headline_survives_a_failed_call_and_busy_news(self):
        self.hold(opened=CLOCK - timedelta(hours=2))
        self.items = [headline("bad", "AAPL recalls every phone")]
        self.fail_both(0)
        self.burst(2)
        first = self.calls()
        self.later(6, MATERIAL)
        self.assertIn("recalls every phone", "\n".join(self.asked()[first:]))
        self.assertEqual([self.acts(m) for m in (5, 6, 36, 37)], [False, True, True, False])
        for minute in range(12, 120, 6):                                     # judged once, so it acts once
            self.later(minute, QUIET)
        self.assertEqual(sum("recalls every phone" in text for text in self.asked()[first:]), 1)
        self.assertFalse(any(self.acts(minute) for minute in range(37, 120)))
        self.assertEqual(self.waiting(), set())

    def test_a_headline_seen_between_two_requests_is_remembered(self):
        self.hold(opened=CLOCK - timedelta(hours=2))
        self.check(0, QUIET)
        self.items.append(headline("bad", "AAPL recalls every phone", at=CLOCK + timedelta(minutes=1)))
        self.check(2)                                                        # seen, but too soon for a request
        self.assertEqual((self.calls(), self.waiting()), (1, {"bad"}))
        self.burst(4)
        self.check(6, MATERIAL)
        self.assertIn("recalls every phone", self.asked()[1])
        self.assertTrue(self.acts(6))

    def test_a_crashed_check_keeps_its_headlines(self):
        self.hold(opened=CLOCK - timedelta(hours=2))
        with patch.object(ai_router, "ask_json", side_effect=RuntimeError("boom")):
            self.assertEqual(self.check(0), ["AAPL"])
        self.burst(2)
        self.check(6, MATERIAL)
        self.assertIn("cuts its outlook", self.asked()[0])

    def sixteen_requests(self, reply):
        """The worst case: a full memory, lines so long that two fit, and more news than the requests can take."""
        self.hold(opened=CLOCK - timedelta(hours=2))
        self.items = []
        line = dict(title="AAPL " + "x" * 190, publisher="P" * 60, macro=True,
                    insights=[{"ticker": "AAPL", "sentiment": "negative", "reasoning": ""}])
        ai_router.update_settings(daily_cap_usd=0)                           # nothing can be sent yet
        for minute in (0, 2, 4, 5, 7):
            self.burst(minute, **line)
            self.later(minute)
        full = self.waiting()
        self.assertEqual((len(full), news_watch.MAX_WAITING), (32, 32))
        self.assertFalse(any(marker.startswith("m7-") for marker in full))   # newer ones took no place
        ai_router.update_settings(daily_cap_usd=5)
        for minute in range(12, 12 + 6 * 16, 6):
            self.burst(minute, **line)
            self.later(minute, reply)
            self.assertLessEqual(len(self.waiting()), 32)
        sent = [re.findall(r"x (\d+-\d)", text) for text in self.asked()]
        self.assertEqual([len(batch) for batch in sent], [2] * 16)
        self.assertEqual(full - {f"m{marker}" for marker in sum(sent, [])}, set())

    def test_every_waiting_headline_is_judged_within_sixteen_requests(self):
        self.sixteen_requests(QUIET)

    def test_every_waiting_headline_is_sent_within_sixteen_failing_requests(self):
        self.sixteen_requests(httpx.Response(500))

    def test_the_newest_headline_does_not_wait_behind_the_backlog(self):
        self.hold(opened=CLOCK - timedelta(hours=2))
        ai_router.update_settings(daily_cap_usd=0)
        for minute in (0, 2, 4):
            self.burst(minute)
            self.check(minute)
        ai_router.update_settings(daily_cap_usd=5)
        self.items.append(headline("bad", "AAPL recalls every phone", at=CLOCK + timedelta(minutes=5)))
        self.check(6, MATERIAL)
        self.assertIn("recalls every phone", self.asked()[0])
        self.assertEqual(self.asked()[0].count("\n") + 1, 6)

    def two_busy_hours(self, reply):
        self.hold(opened=CLOCK - timedelta(hours=2))
        self.hold_too(CLOCK - timedelta(minutes=30))                         # so up to two requests at a time
        self.items = [headline("old", at=CLOCK - timedelta(minutes=40))]
        for minute in range(0, 120, 2):
            self.burst(minute, 6)
            self.providers.deepseek.clear()
            self.later(minute, reply, reply)
        return self.calls(), len(self.providers.calls("api.openai.com"))

    def test_paid_calls_stay_bounded_on_a_day_of_constant_news(self):
        self.assertEqual(self.two_busy_hours(QUIET), (21, 0))                # every 6 minutes, and one for "old"

    def test_paid_calls_stay_bounded_when_every_call_fails(self):
        # 20 rounds of two groups, one fallback each. DeepSeek's circuit breaker skips it for the second group.
        self.assertEqual(self.two_busy_hours(httpx.Response(500)), (20, 40))

    def test_waiting_headlines_keep_to_the_positions_opened_before_them(self):
        run_id, _ = self.hold(opened=CLOCK - timedelta(hours=2))
        self.items = [headline("bad", "AAPL recalls every phone")]
        self.fail_both(0)
        self.hold_too(CLOCK + timedelta(minutes=1))                          # opened after the headline
        self.burst(3)
        self.later(6, MATERIAL, QUIET)
        self.assertEqual(["recalls" in text for text in self.asked()[-2:]], [True, False])
        self.assertEqual((self.acts(6), self.acts(6, opened=CLOCK + timedelta(minutes=1))), (True, False))

        news_watch.clear()
        self.items = [headline("bad", "AAPL recalls every phone")]
        self.fail_both(20)
        with transaction(self.db) as c:                                      # the one position it concerned is sold
            c.execute("UPDATE automation_positions SET status='closed' WHERE run=?", (run_id,))
        self.later(26, MATERIAL)
        self.assertEqual((news_watch._verdicts, self.acts(26)), ({}, False))

    def test_headlines_of_a_closed_position_make_way_in_a_full_memory(self):
        run_id, _ = self.hold(opened=CLOCK - timedelta(hours=2))
        self.hold_too(CLOCK + timedelta(minutes=7))
        ai_router.update_settings(daily_cap_usd=0)
        for minute in (0, 2, 4, 6):
            self.burst(minute)
            self.check(minute)
        self.items.append(headline("bad", "AAPL recalls every phone", at=CLOCK + timedelta(minutes=8)))
        self.check(8)
        self.assertEqual((len(self.waiting()), "bad" in self.waiting()), (32, False))    # full of the first position's
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET status='closed' WHERE run=?", (run_id,))
        self.check(10)
        self.assertEqual((len(self.waiting()), "bad" in self.waiting()), (32, True))

    def test_waiting_headlines_are_forgotten_with_the_news_window(self):
        self.hold(opened=CLOCK - timedelta(days=1))
        self.fail_both(0)
        self.assertEqual(self.waiting(), {"n1"})
        calls = self.calls()
        self.later(24 * 60 - 119)                                            # 09:01 ET, after the next close
        self.assertEqual((self.calls(), self.waiting()), (calls, set()))

    def test_the_exit_engine_never_reads_the_waiting_headlines(self):
        class Loaded(dict):
            def fail(self, *_args):
                raise AssertionError("the exit engine read the waiting headlines")
            get = __getitem__ = __iter__ = __len__ = items = values = keys = __contains__ = fail

        self.hold()
        self.check(0, MATERIAL)
        self.base = CLOCK
        with patch.object(news_watch, "_waiting", Loaded()):
            self.assertEqual(self.bar(0, 101.0), (100.0, "event_tighten"))
            self.assertEqual(news_watch.status("AAPL", "long", self.opened.isoformat(), CLOCK)["state"], "active")


class ScopeTests(WatchCase):
    def test_open_positions_of_running_and_stopped_runs_with_news_on(self):
        run_id, _ = self.hold()

        def held():
            return sorted(news_watch.held(self.db))

        self.assertEqual(held(), ["AAPL"])
        for sql, on, off in (("UPDATE automation_run_settings SET ignore_news=? WHERE run=?", 1, 0),
                             ("UPDATE paper_automation_runs SET replay_start=? WHERE id=?", CLOCK.isoformat(), None),
                             ("UPDATE automation_positions SET status=? WHERE run=?", "closed", "exiting")):
            for value, expected in ((on, []), (off, ["AAPL"])):
                with transaction(self.db) as c:
                    c.execute(sql, (value, run_id))
                self.assertEqual(held(), expected, sql)
        with transaction(self.db) as c:
            c.execute("UPDATE paper_automation_runs SET enabled=0")
        self.assertEqual(held(), ["AAPL"])
        for status in ("pending", "cancelled", "error"):
            with transaction(self.db) as c:
                c.execute("UPDATE automation_positions SET status=?", (status,))
            self.assertEqual(held(), [])

    def test_no_work_without_positions_news_key_or_an_open_session(self):
        self.assertEqual(self.check(0), [])
        self.hold()
        self.assertEqual(self.check(12 * 60), [])                    # 23:00 ET
        self.assertEqual(self.check(-121), [])                       # 08:59 ET
        self.assertEqual(self.check(300), [])                        # 16:00 ET, the close
        self.assertEqual(self.check(-3 * 24 * 60 - 60), [])          # Saturday 10:00 ET
        with patch.dict(os.environ, {news.KEY_NAME: ""}):
            self.assertEqual(self.check(0), [])
        self.assertEqual((self.fetched, self.calls()), ([], 0))

    def test_news_since_the_last_close_is_judged_before_the_open(self):
        self.hold(opened=CLOCK - timedelta(days=7))
        for days, closed, lookback in ((0, CLOCK.replace(day=14, hour=21), news.LOOKBACK),           # Tuesday
                                       (1, CLOCK.replace(day=11, hour=21), timedelta(days=3))):      # Monday
            news_watch.clear()
            self.lookbacks.clear()
            self.items = [headline("before", at=closed - timedelta(minutes=5))]
            self.assertEqual(self.check(-120 - days * 24 * 60), ["AAPL"])                            # 09:00 ET
            self.assertEqual(news_watch._verdicts, {})
            self.items.append(headline("after", at=closed + timedelta(minutes=5)))
            self.check(-120 - days * 24 * 60, MATERIAL)
            opening = CLOCK - timedelta(days=days, minutes=90)
            self.assertTrue(news_watch.material("AAPL", opening, "long", self.opened.isoformat()))
            self.assertEqual(self.lookbacks, {lookback})

    def test_half_days_and_holidays(self):
        self.hold()
        self.items = []
        def at(day, hour, minute, month=12):                         # UTC; 5 hours ahead of New York
            return bool(asyncio.run(news_watch.check(self.db, now=CLOCK.replace(
                month=month, day=day, hour=hour, minute=minute))))
        self.assertEqual([at(24, 13, 59), at(24, 14, 0), at(24, 17, 59), at(24, 18, 0)],   # closes 13:00 ET
                         [False, True, True, False])
        self.assertEqual([at(25, 14, 0), at(25, 16, 0), at(26, 16, 0)], [False] * 3)       # Christmas, Saturday
        self.assertEqual([at(27, 17, 59, 11), at(27, 18, 30, 11)], [True, False])          # after Thanksgiving

    def test_the_symbol_cap_rotates(self):
        held = [{"side": "long", "interval": "1m", "horizon": None, "opened": CLOCK.timestamp()}]
        with patch.object(news_watch, "MAX_SYMBOLS", 2), patch.object(self, "items", []), \
                patch.object(news_watch, "held", return_value={s: held for s in ("A", "B", "C")}):
            self.assertEqual([self.check(0), self.check(2), self.check(4)], [["A", "B"], ["C", "A"], ["B", "A"]])

    def test_a_headline_acts_once_also_when_its_position_disappears_for_a_while(self):
        self.hold()
        self.check(0, MATERIAL)
        for status in ("error", "open"):                             # an uncertain exit that was resolved
            with transaction(self.db) as c:
                c.execute("UPDATE automation_positions SET status=?", (status,))
            self.check(40)
        self.assertEqual((self.calls(), self.acts(40)), (1, False))

    def test_live_accounts_and_manual_holdings_are_never_read(self):
        self.hold()
        read, connect = set(), news_watch._connect

        def watched(db_path):
            connection = connect(db_path)

            def authorize(action, table, *_):
                if action == sqlite3.SQLITE_READ:
                    read.add(table)
                return sqlite3.SQLITE_OK if action in (sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT,
                                                       sqlite3.SQLITE_FUNCTION) else sqlite3.SQLITE_DENY
            connection.set_authorizer(authorize)
            return connection

        with patch.object(news_watch, "_connect", watched):
            self.assertEqual(self.check(0, MATERIAL), ["AAPL"])
        self.assertEqual(read, {"automation_positions", "paper_automation_runs", "automation_run_settings"})
        with open(news_watch.__file__, encoding="utf-8") as source:
            self.assertIsNone(re.search(r"live_|manual_|broker", source.read()))

    def test_no_database_or_memory_lock_is_held_while_the_model_answers(self):
        self.hold()
        seen = []

        async def slow(*_args, **_kwargs):
            await asyncio.sleep(0)
            seen.append(news_watch._lock.acquire(blocking=False))
            news_watch._lock.release()
            with closing(sqlite3.connect(self.db, timeout=0)) as other:      # another writer gets in at once
                other.execute("BEGIN IMMEDIATE")
                other.rollback()
            return ai_router.AIResult(None, "none", None, False, "timeout", 0.0)

        with patch.object(ai_router, "ask_json", slow):
            self.check(0)
        self.assertEqual(seen, [True])


class LoopTests(WatchCase):
    def test_cancellation_during_a_model_call_is_clean(self):
        self.hold()
        before = threading.active_count()

        async def scenario():
            asked = asyncio.Event()

            async def hang(*_args, **_kwargs):
                asked.set()
                await asyncio.Event().wait()

            with patch.object(ai_router, "ask_json", hang), \
                    patch.object(news_watch, "trading_bounds", return_value=(CLOCK, CLOCK + timedelta(days=3650))), \
                    patch.object(news_watch, "datetime", pa.datetime):
                task = asyncio.create_task(news_watch.run(self.db))
                await asyncio.wait_for(asked.wait(), 5)
                task.cancel()
                done, _ = await asyncio.wait({task}, timeout=5)
            self.assertTrue(done and task.cancelled())
            self.assertEqual(asyncio.all_tasks() - {asyncio.current_task()}, set())

        asyncio.run(scenario())
        self.assertLessEqual(threading.active_count(), before + 1)
        self.assertEqual(news_watch._verdicts, {})

    def test_a_failed_pass_does_not_end_the_loop_and_the_switch_does(self):
        passes = []

        async def failing(_db):
            passes.append(1)
            raise sqlite3.OperationalError("busy")

        async def scenario():
            task = asyncio.create_task(news_watch.run(self.db))
            while len(passes) < 3:
                await asyncio.sleep(0.001)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        with patch.object(news_watch, "check", failing), patch.object(news_watch, "WATCH_SECONDS", 0):
            asyncio.run(asyncio.wait_for(scenario(), 5))
            count = len(passes)
            with patch.dict(os.environ, {news_watch.ENABLE_NAME: "0"}):
                asyncio.run(asyncio.wait_for(news_watch.run(self.db), 5))
        self.assertEqual(len(passes), count)


class RestartTests(WatchCase):
    """Verdicts are stored, and ``restore`` brings them back after the process memory is gone."""

    def restart(self, minutes=0):
        news_watch.clear()
        self.assertFalse(self.acts(minutes))
        return news_watch.restore(self.db, now=CLOCK + timedelta(minutes=minutes))

    def test_a_running_window_survives_a_restart_and_the_headline_is_not_judged_again(self):
        self.hold()
        self.check(0, MATERIAL)
        before = dict(news_watch._verdicts)
        self.assertEqual(self.restart(5), 1)
        self.assertEqual(news_watch._verdicts, before)
        self.assertEqual([self.acts(m) for m in (-1, 0, 30, 31)], [False, True, True, False])
        self.assertEqual(self.event(), "tighten")
        self.check(10)
        self.check(40)
        self.assertEqual((self.calls(), self.acts(40)), (1, False))          # judged once, so it acts once

    def test_the_stored_verdict_is_readable_for_other_readers(self):
        self.hold()
        self.check(0, MATERIAL)
        [row] = self.rows("SELECT * FROM news_verdicts")
        self.assertEqual((row["symbol"], row["verdict"], row["materiality"], row["action"], row["provider"]),
                         ("AAPL", "adverse", "material", "tighten", "deepseek"))
        self.assertIn("AAPL cuts its outlook", row["summary"])
        verdict = news_store.active_tighten_verdict(self.db, "AAPL", now=CLOCK + timedelta(minutes=30), side="long")
        self.assertEqual((verdict["article_ids"], verdict["context"]["side"]), (["n1"], "long"))
        self.assertIsNone(news_store.active_tighten_verdict(self.db, "AAPL", now=CLOCK + timedelta(minutes=31)))

    def test_a_verdict_before_the_open_still_waits_for_the_open(self):
        self.hold(opened=CLOCK - timedelta(days=1))
        self.items = [headline("night", at=CLOCK - timedelta(hours=8))]
        self.check(-119, MATERIAL)                                           # 09:01 ET
        self.restart(-110)
        self.assertEqual([self.acts(m) for m in (-110, -91, -90, -60, -59)], [False, False, True, True, False])
        self.assertIsNone(news_store.active_tighten_verdict(self.db, "AAPL", now=CLOCK - timedelta(minutes=91)))

    def test_harmless_and_other_side_verdicts_keep_their_meaning(self):
        self.hold()
        self.check(0, GOOD)
        self.assertEqual(self.restart(1), 1)
        status = news_watch.status("AAPL", "long", self.opened.isoformat(), CLOCK + timedelta(minutes=1))
        self.assertEqual((status["state"], status["effect"]), ("favorable", "favorable"))
        self.assertFalse(self.acts(1) or self.acts(1, side="short"))
        self.check(6)
        self.assertEqual(self.calls(), 1)

    def test_restore_keeps_memory_drops_old_verdicts_and_skips_damaged_rows(self):
        self.hold(opened=CLOCK - timedelta(days=5))
        self.check(0, MATERIAL)
        self.assertEqual(news_watch.restore(self.db, now=CLOCK), 0)          # already known
        self.assertEqual(len(news_watch._verdicts["AAPL", "long"]), 1)
        with transaction(self.db) as c:
            c.execute("""INSERT INTO news_verdicts (symbol, as_of_utc, verdict, materiality, action, summary,
                                                    article_ids_json, created_at)
                         VALUES ('AAPL', '2026-12-15T15:59:00Z', 'adverse', 'material', 'none', '',
                                 '{"article_ids": [], "context": {"source": "held_news"}}', '2026-12-15T15:59:00Z'),
                                ('MSFT', '2026-12-15T15:59:00Z', 'adverse', 'material', 'none', 'Another task', '[]',
                                 '2026-12-15T15:59:00Z')""")
        with self.assertLogs("backend.news_watch", "WARNING"):
            self.assertEqual(self.restart(1), 1)
        self.assertEqual(set(news_watch._verdicts), {("AAPL", "long")})
        news_watch.clear()
        news_watch.restore(self.db, now=CLOCK + timedelta(days=3))
        self.assertEqual(news_watch._verdicts, {})

    def test_a_verdict_acts_even_when_it_cannot_be_stored(self):
        self.hold()
        with patch.object(news_store, "save_verdict", side_effect=sqlite3.OperationalError("locked")), \
                self.assertLogs("backend.news_watch", "WARNING") as logs:
            self.check(0, MATERIAL)
        self.assertTrue(self.acts())
        self.assertIn("could not be stored", logs.output[0])

    def test_the_task_restores_before_its_first_pass_and_a_failure_does_not_stop_the_watch(self):
        self.hold()
        self.check(0, MATERIAL)
        seen, restore = [], news_watch.restore

        def flaky(db_path):
            if not seen:
                seen.append("failed")
                raise sqlite3.OperationalError("locked")
            seen.append("restored")
            return restore(db_path, now=CLOCK)

        async def passing(_db):
            seen.append(self.acts())
            self.assertEqual(news._db_path[0], self.db)

        async def scenario():
            task = asyncio.create_task(news_watch.run(self.db))
            while len(seen) < 6:
                await asyncio.sleep(0.001)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        news_watch.clear()
        with patch.object(news_watch, "restore", flaky), patch.object(news_watch, "check", passing), \
                patch.object(news_watch, "WATCH_SECONDS", 0):
            asyncio.run(asyncio.wait_for(scenario(), 5))
        self.assertEqual(seen[:5], ["failed", False, "restored", True, True])
        self.assertIsNone(news._db_path[0])

    def test_reading_a_verdict_never_touches_the_database(self):
        self.hold()
        self.check(0, MATERIAL)
        with patch.object(sqlite3, "connect", side_effect=AssertionError("the exit engine must not wait for SQLite")):
            self.assertTrue(self.acts())
            self.assertEqual(news_watch.status("AAPL", "long", self.opened.isoformat(), CLOCK)["state"], "active")


class InsightTests(WatchCase):
    def note(self, run_id):
        with patch.object(news_watch, "datetime", pa.datetime):
            return pa.automation_state(self.db, run_id)["symbols"][0]["held_news"]

    def test_run_insights_say_what_the_news_does_now(self):
        run_id, _ = self.hold()
        self.assertEqual(self.note(run_id)["reason"],
                         "No news verdict yet. Only headlines published after this position opened are checked.")
        seed()
        self.assertEqual(self.note(run_id), {
            "symbol": "AAPL", "material": True, "checked_at": CLOCK.isoformat(),
            "reason": "Material bad news: until 11:30 ET the stop is kept within 1 ATR of the last 1-minute close."})
        seed(effect="unclear")
        self.assertTrue(self.note(run_id)["reason"].startswith("Material news: until 11:30 ET the stop is kept"))
        seed(at=CLOCK + timedelta(minutes=5))                      # what a verdict before the open looks like
        self.assertEqual(self.note(run_id)["reason"], "Material bad news: from the open until 11:35 ET the stop is "
                                                      "kept within 1 ATR of the last 1-minute close.")
        for at, until in ((CLOCK - timedelta(hours=1), "10:30 ET"), (CLOCK - timedelta(days=1), "11:30 ET on Dec 14")):
            seed(at=at)
            self.assertEqual((self.note(run_id)["material"], self.note(run_id)["reason"]),
                             (True, f"Material bad news acted on the stop until {until}. The stop does not move back "
                                    "and the normal exit rules continue."))
        seed(effect="favorable")
        self.assertEqual((self.note(run_id)["material"], self.note(run_id)["reason"]),
                         (True, "Material good news: it does not change the stop."))
        with transaction(self.db) as c:
            c.execute("UPDATE paper_automation_runs SET enabled=0")
        self.assertIn("good news", self.note(run_id)["reason"])                 # stopped, still watched
        seed(material=False)
        self.assertEqual((self.note(run_id)["material"], self.note(run_id)["reason"]),
                         (False, "Recent news was judged not material to this position."))
        seed(published=self.opened - timedelta(minutes=1))
        self.assertIn("No news verdict yet", self.note(run_id)["reason"])       # it opened after that headline
        seed()
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET exit_state=NULL")
        self.assertEqual(self.note(run_id)["reason"],
                         "Material bad news, but this position's exit rule does not react to news.")
        with patch.dict(os.environ, {news_watch.ENABLE_NAME: "0"}):
            self.assertIn("turned off", self.note(run_id)["reason"])
        with patch.dict(os.environ, {news.KEY_NAME: ""}):
            self.assertIn("not configured", self.note(run_id)["reason"])
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET status='closed'")
        self.assertIsNone(self.note(run_id))

    def test_an_active_window_is_shown_over_later_harmless_news(self):
        run_id, _ = self.hold()
        self.check(-2, MATERIAL)
        self.items.append(headline("n2", at=CLOCK + timedelta(minutes=3)))
        self.check(4, GOOD)
        self.assertIn("until 11:28 ET", self.note(run_id)["reason"])


class DeterministicPathTests(unittest.TestCase):
    """Without WatchCase, whose fixed clock would keep the soak from running its own."""

    def test_backtest_and_replay_soak_never_read_the_live_map(self):
        profile = exits.default_profile("swing").to_dict()
        bars, votes = synthetic(30), [1] + [0] * 29

        def results():
            backtest = run_with_votes(bars, votes, backtest_request(exit_profile=profile))
            soak = replay_soak.run_scenario("gap_down_stop", 3, horizon="scalp")
            self.assertTrue(any(e.get("engine") for e in soak.events))           # the exit engine did act
            return json.dumps(backtest, sort_keys=True, default=str), soak.events, soak.failures

        quiet = results()

        class Loaded(dict):
            """A map that fails the test when read."""
            def get(self, *_args):
                raise AssertionError("a deterministic path read the live news map")

        with patch.object(news_watch, "_verdicts", Loaded()):
            self.assertEqual(results(), quiet)

    def test_the_soak_guard_accepts_the_read_in_any_call_style(self):
        seen, monitor = [], pa.monitor_exits

        def probe(*args, **kwargs):
            seen.append((news_watch.material("AAPL", CLOCK, "long", CLOCK.isoformat()),
                         news_watch.material("AAPL", now=CLOCK, side="long", opened=CLOCK.isoformat())))
            return monitor(*args, **kwargs)

        with patch.object(pa, "monitor_exits", probe):
            replay_soak.run_scenario("gap_down_stop", 3, horizon="scalp")
        self.assertEqual(set(seen), {(False, False)})


del ProfileCase
