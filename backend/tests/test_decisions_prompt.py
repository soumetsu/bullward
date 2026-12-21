"""Tier-2 supervisor prompt building, the ignore_news flag and the redesigned scanner. No network."""
import asyncio
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from backend import decisions, news, scanner
from backend.observations import initialize_database
from backend.paper import transaction

NEWS = {"status": "ok", "summary": "- 2026-12-15T14:00 Wire [AAPL:-]: Earnings tonight (macro/catalyst)", "count": 1}


def facts(crossover="up", shares=0, signals=None):
    data = {
        "symbol": "AAPL", "interval": "5m", "candle_timestamp": "2026-12-15T15:00:00Z",
        "decision_time": "2026-12-15T15:05:00Z", "close": 10,
        "sma": {"short": 10.2, "long": 10.0, "short_window": 2, "long_window": 3, "crossover": crossover},
        "account": {"book": "live", "cash": "1000", "shares": shares}, "order_size": 1, "sell_size": 1,
        "market_source": "fixture", "market_data": "recorded",
    }
    if signals is not None:
        data["signals"] = signals
    return data


def answer(choices):
    return {"id": "fixture", "answers": [{"type": "choice", "name": k, "choice": v} for k, v in choices.items()]}


class Provider:
    """Records each call; answers analyst and reviewer questions from a table."""
    def __init__(self, **analyst):
        self.analyst = {"paper_action": "buy", "action": "buy", "regime": "trend", "strategy": "sma",
                        "catalyst": "clear", **analyst}
        self.calls = []

    def __call__(self, snapshot, questions, image=None, context=None):
        self.calls.append({"snapshot": snapshot, "names": [q["name"] for q in questions], "questions": questions,
                           "context": context})
        if context:
            return answer({"verdict": "accept"})
        return answer({q["name"]: self.analyst[q["name"]] for q in questions})


class DecisionCase(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory(dir=Path.cwd())
        self.db = Path(self.directory.name) / "decisions.sqlite3"
        initialize_database(self.db)
        self.env = patch.dict(os.environ, {news.ENABLE_NAME: "", decisions.SUPERVISOR_ENV: "",
                                           news.KEY_NAME: "", "OPENAI_API_KEY": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.directory.cleanup()

    def snapshot(self, policy=None, **kwargs):
        data = {"id": str(uuid4()), "facts": facts(**kwargs), "candles": [], "indicators": {}, "missing": [],
                "replay": None}
        if policy:
            data["ai_policy"] = policy
        with transaction(self.db) as connection:
            connection.execute("INSERT INTO decision_snapshots VALUES (?, ?)", (data["id"], json.dumps(data)))
        return data["id"]

    def fetcher(self):
        calls = []

        def fetch(symbol):
            calls.append(symbol)
            return dict(NEWS)
        return fetch, calls


class LegacyShapeTests(DecisionCase):
    def test_defaults_keep_legacy_questions_and_fetch_no_news(self):
        provider, (fetch, calls) = Provider(), self.fetcher()
        result = decisions.request_decision(self.db, self.snapshot(), ask=provider, news_fetcher=fetch)
        self.assertEqual([c["names"] for c in provider.calls], [["paper_action"], ["verdict"]])
        self.assertFalse(calls)
        self.assertNotIn("news", result)
        self.assertNotIn("supervisor", result)
        self.assertEqual((result["status"], result["proposal"], result["quantity"]), ("valid", "buy", 1))

    def test_sma_rejection_message_unchanged(self):
        result = decisions.request_decision(self.db, self.snapshot(crossover="down"), ask=Provider())
        self.assertIn("requires a confirmed up SMA crossover", result["explanation"])


class NewsFlagTests(DecisionCase):
    def test_ignore_news_true_never_fetches_even_when_enabled(self):
        provider, (fetch, calls) = Provider(), self.fetcher()
        with patch.dict(os.environ, {news.ENABLE_NAME: "1"}):
            decisions.request_decision(self.db, self.snapshot(), ask=provider, news_fetcher=fetch, ignore_news=True)
            decisions.request_decision(self.db, self.snapshot(policy={"ignore_news": True}), ask=provider,
                                       news_fetcher=fetch)
        self.assertFalse(calls)
        self.assertTrue(all("news" not in c["snapshot"] for c in provider.calls))

    def test_news_included_when_enabled(self):
        provider, (fetch, calls) = Provider(), self.fetcher()
        result = decisions.request_decision(self.db, self.snapshot(), ask=provider, news_fetcher=fetch,
                                            ignore_news=False)
        self.assertEqual(calls, ["AAPL"])
        self.assertEqual(provider.calls[0]["snapshot"]["news"], NEWS["summary"])
        self.assertEqual(result["news"]["status"], "ok")
        # The stored snapshot remains frozen evidence; news is recorded on the decision only.
        self.assertNotIn("news", decisions.get_snapshot(self.db, result["snapshot_id"]))

    def test_snapshot_policy_and_env_default(self):
        provider, (fetch, calls) = Provider(), self.fetcher()
        decisions.request_decision(self.db, self.snapshot(policy={"ignore_news": False}), ask=provider,
                                   news_fetcher=fetch)
        with patch.dict(os.environ, {news.ENABLE_NAME: "true"}):
            decisions.request_decision(self.db, self.snapshot(), ask=provider, news_fetcher=fetch)
        self.assertEqual(calls, ["AAPL", "AAPL"])

    def test_news_failure_degrades_to_decision_without_news(self):
        def broken(symbol):
            raise RuntimeError("down")
        provider = Provider()
        result = decisions.request_decision(self.db, self.snapshot(), ask=provider, news_fetcher=broken,
                                            ignore_news=False)
        self.assertEqual(result["news"]["status"], "error")
        self.assertEqual(result["status"], "valid")
        self.assertNotIn("news", provider.calls[0]["snapshot"])

    def test_ask_openai_payload_carries_news_only_when_present(self):
        seen = []

        def transport(request, timeout):
            seen.append(json.loads(request.data)["input"][0]["content"][0]["data"])
            return BytesIO(json.dumps(answer({"paper_action": "wait"})).encode())
        snapshot = {"id": "s1", "facts": facts()}
        with patch.dict(os.environ, {"OPENAI_API_KEY": "fixture"}), patch("backend.decisions.urlopen", transport):
            decisions.ask_openai(snapshot, decisions._analyst_questions(False))
            decisions.ask_openai({**snapshot, "news": "- headline"}, decisions._analyst_questions(False))
        self.assertNotIn("news", seen[0])
        self.assertEqual(seen[1]["news"], "- headline")


class SupervisorTests(DecisionCase):
    def test_supervisor_questions_are_compact_choices(self):
        provider = Provider()
        signals = {"RSI+EMA+VWAP": {"crossover": "up", "ready": True}, "MACD+RSI": {"crossover": None, "ready": False}}
        result = decisions.request_decision(self.db, self.snapshot(signals=signals), ask=provider, supervisor=True,
                                            ignore_news=False, news_fetcher=self.fetcher()[0])
        analyst, reviewer = provider.calls
        self.assertEqual(analyst["names"], ["paper_action", "regime", "strategy", "catalyst"])
        self.assertTrue(all(q["type"] == "choice" for q in analyst["questions"]))
        strategy = next(q for q in analyst["questions"] if q["name"] == "strategy")
        self.assertEqual([c["value"] for c in strategy["choices"]], ["sma", "RSI+EMA+VWAP"])
        self.assertIn("IV crush", analyst["questions"][0]["instructions"])
        self.assertIn("theta", analyst["questions"][0]["instructions"])
        self.assertEqual(reviewer["names"], ["verdict"])
        self.assertEqual(result["supervisor"], {"regime": "trend", "strategy": "sma", "catalyst": "clear"})
        self.assertEqual(result["status"], "valid")

    def test_no_catalyst_question_without_news(self):
        provider = Provider()
        decisions.request_decision(self.db, self.snapshot(policy={"supervisor": True}), ask=provider)
        self.assertEqual(provider.calls[0]["names"], ["paper_action", "regime"])

    def test_chosen_strategy_signal_authorizes_not_only_sma(self):
        signals = {"ORB+VWAP": {"crossover": "up", "ready": True}}
        provider = Provider(strategy="ORB+VWAP")
        result = decisions.request_decision(self.db, self.snapshot(crossover=None, signals=signals), ask=provider,
                                            supervisor=True)
        self.assertEqual((result["status"], result["quantity"]), ("valid", 1))
        blocked = decisions.request_decision(self.db, self.snapshot(crossover=None, signals=signals),
                                             ask=Provider(strategy="sma"), supervisor=True)
        self.assertEqual(blocked["status"], "invalid_proposal")

    def test_model_cannot_invent_direction(self):
        signals = {"RSI+ADX": {"crossover": "down", "ready": True}}
        result = decisions.request_decision(self.db, self.snapshot(crossover=None, signals=signals),
                                            ask=Provider(strategy="RSI+ADX"), supervisor=True)
        self.assertEqual(result["status"], "invalid_proposal")
        self.assertIn("RSI+ADX signal", result["explanation"])

    def test_catalyst_veto_blocks_entries_but_not_exits(self):
        fetch = self.fetcher()[0]
        entry = decisions.request_decision(self.db, self.snapshot(), ask=Provider(catalyst="veto"), supervisor=True,
                                           ignore_news=False, news_fetcher=fetch)
        self.assertEqual(entry["status"], "invalid_proposal")
        self.assertFalse(entry["eligible_for_paper_order"])
        exit_ = decisions.request_decision(self.db, self.snapshot(crossover="down", shares=2),
                                           ask=Provider(paper_action="close", catalyst="veto"), supervisor=True,
                                           ignore_news=False, news_fetcher=fetch)
        self.assertEqual((exit_["status"], exit_["quantity"]), ("valid", 2))


class CritiqueTests(unittest.TestCase):
    def test_post_trade_critique_is_compact(self):
        seen = []

        def ask(snapshot, questions, image=None, context=None):
            seen.append(snapshot)
            return answer({"critique": "premium_decay", "adjustment": "prefer_spread"})
        result = decisions.request_critique({"id": "t1", "symbol": "SPY", "pnl": "-40", "iv_change": -0.08,
                                             "candles": list(range(500))}, ask=ask)
        self.assertEqual(result, {"status": "valid", "critique": "premium_decay", "adjustment": "prefer_spread",
                                  "explanation": None})
        self.assertNotIn("candles", seen[0]["facts"])


class ScannerTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {news.ENABLE_NAME: "", "OPENAI_API_KEY": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def run_screen(self, snapshot, reply=None, **kwargs):
        payloads = []

        async def model(payload):
            payloads.append(payload)
            return reply or scanner.Screen(regime="trend", catalyst="clear", proceed=True)
        return asyncio.run(scanner.screen(snapshot, run_model=model, **kwargs)), payloads

    def test_no_computed_signal_skips_model(self):
        (selected, evidence), payloads = self.run_screen({"id": "s", "facts": facts(crossover=None), "missing": []})
        self.assertFalse(selected)
        self.assertFalse(payloads)
        self.assertIn("No computed signal", evidence)

    def test_payload_is_compact_without_echo_fields(self):
        (selected, _), payloads = self.run_screen({"id": "snap-1", "facts": facts(), "missing": []})
        self.assertTrue(selected)
        payload, = payloads
        self.assertNotIn("snapshot_id", payload)
        self.assertEqual(payload["signals"], {"sma": "up"})
        self.assertNotIn("news", payload)

    def test_news_only_when_enabled(self):
        calls = []

        def fetch(symbol):
            calls.append(symbol)
            return dict(NEWS)
        snapshot = {"id": "s", "facts": facts(), "missing": []}
        _, payloads = self.run_screen(snapshot, news_fetcher=fetch, ignore_news=True)
        self.assertFalse(calls)
        self.assertNotIn("news", payloads[0])
        _, payloads = self.run_screen(snapshot, news_fetcher=fetch, ignore_news=False)
        self.assertEqual(calls, ["AAPL"])
        self.assertEqual(payloads[0]["news"], NEWS["summary"])

    def test_veto_screens_entries_but_never_exits(self):
        veto = scanner.Screen(regime="event", catalyst="veto", proceed=False, note="CPI in ten minutes")
        (selected, evidence), _ = self.run_screen({"id": "s", "facts": facts(), "missing": []}, reply=veto)
        self.assertFalse(selected)
        self.assertIn("Screened out", evidence)
        (selected, _), _ = self.run_screen({"id": "s", "facts": facts(crossover="down", shares=3), "missing": []},
                                           reply=veto)
        self.assertTrue(selected)

    def test_requires_an_available_provider_without_injected_model(self):
        selected, evidence = asyncio.run(scanner.screen({"id": "s", "facts": facts(), "missing": []}))
        self.assertEqual((selected, evidence), (False, "Scanner requires an available AI provider."))


if __name__ == "__main__":
    unittest.main()
