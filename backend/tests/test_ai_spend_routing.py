"""Prompt 87 H7 (R2c C5, R3 Z15): the trade reviewer and the Analyzer reserve and record spend under the shared
daily AI cap and usage ledger, stay on OpenAI, and never call the provider once the cap is reached."""

import asyncio
from io import BytesIO
import json
import os
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from backend import ai_router, analyzer, decisions, strategy_picker
from backend.tests.test_decisions_prompt import answer, facts

SNAPSHOT = {"id": "s1", "facts": facts()}


def usage_for(task):
    return [row for row in ai_router.task_settings()["usage"] if row["task"] == task]


@pytest.fixture(autouse=True)
def openai_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-key")
    monkeypatch.setenv("OPEN_API_KEY", "")
    monkeypatch.setenv("BULLWARD_AI_DAILY_CAP_USD", "")


def test_trade_review_call_is_recorded_on_the_ledger():
    calls = []

    def transport(request, timeout):
        calls.append(request.full_url)
        body = dict(answer({"paper_action": "wait"}), usage={"input_tokens": 1200, "output_tokens": 80})
        return BytesIO(json.dumps(body).encode())

    with patch("backend.decisions.urlopen", transport):
        result = decisions.ask_openai(SNAPSHOT, decisions._analyst_questions(False))
    assert result["answers"] and len(calls) == 1
    [row] = usage_for("trade_review")
    assert (row["provider"], row["calls"], row["input_tokens"], row["output_tokens"]) == ("openai", 1, 1200, 80)
    assert row["est_cost_usd"] > 0


def test_trade_review_is_skipped_without_a_call_when_the_cap_is_reached():
    ai_router.update_settings(daily_cap_usd=0)
    with patch("backend.decisions.urlopen", side_effect=AssertionError("called OpenAI over the cap")):
        with pytest.raises(decisions.ProviderFailure, match="spend cap"):
            decisions.ask_openai(SNAPSHOT, decisions._analyst_questions(False))


def test_trade_review_keeps_the_original_rate_limit_failure():
    def transport(request, timeout):
        raise HTTPError(request.full_url, 429, "Too Many Requests",
                        {"x-ratelimit-reset-requests": "20s"}, BytesIO(b'{"error":{"code":"rate_limit_exceeded"}}'))

    with patch("backend.decisions.urlopen", transport):
        with pytest.raises(decisions.ProviderFailure) as caught:
            decisions.ask_openai(SNAPSHOT, decisions._analyst_questions(False))
    assert caught.value.status == "provider_error"
    assert usage_for("trade_review")[0]["errors"] == 1


class FakeResponses:
    def __init__(self, calls):
        self.calls = calls

    async def create(self, **arguments):
        self.calls.append(arguments["model"])
        FakeClient.inputs.append(arguments["input"])
        FakeClient.arguments.append(arguments)
        return SimpleNamespace(output_text='{"items": []}', usage=SimpleNamespace(input_tokens=900, output_tokens=60))


class FakeClient:
    calls = []
    inputs = []
    arguments = []
    options = []

    def __init__(self, **options):
        FakeClient.options.append(options)
        self.responses = FakeResponses(FakeClient.calls)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


@pytest.fixture
def fake_openai(monkeypatch):
    FakeClient.calls, FakeClient.inputs, FakeClient.arguments, FakeClient.options = [], [], [], []
    monkeypatch.setattr("openai.AsyncOpenAI", FakeClient)

    async def resolve(_client=None):
        raise AssertionError("the Analyzer must call the model the router priced, without separate discovery")

    monkeypatch.setattr(strategy_picker, "resolve_model", resolve)
    monkeypatch.setattr(strategy_picker, "current_model", lambda: "gpt-6-luna")
    return FakeClient


def test_analyzer_call_is_recorded_on_the_ledger(fake_openai):
    model, raw = asyncio.run(analyzer.ask_openai({"targets": []}))
    assert (model, raw, fake_openai.calls) == ("gpt-6-luna", '{"items": []}', ["gpt-6-luna"])
    [row] = usage_for("analyzer")
    assert (row["provider"], row["calls"], row["input_tokens"], row["output_tokens"]) == ("openai", 1, 900, 60)


def test_analyzer_is_skipped_without_a_call_when_the_cap_is_reached(fake_openai):
    ai_router.update_settings(daily_cap_usd=0)
    with pytest.raises(ai_router.SpendCapReached):
        asyncio.run(analyzer.ask_openai({"targets": []}))
    assert fake_openai.calls == []


def test_order_path_and_analyzer_tasks_are_locked_to_openai():
    for task in ("trade_review", "analyzer"):
        with pytest.raises(ValueError, match="stay on OpenAI"):
            ai_router.update_settings(task=task, provider="deepseek")
        with pytest.raises(ValueError, match="stay on OpenAI"):
            ai_router.update_settings(task=task, fallback="deepseek")
    shown = {row["task"]: row for row in ai_router.task_settings()["tasks"]}
    assert shown["trade_review"]["locked"] and shown["analyzer"]["locked"]
    assert (shown["trade_review"]["provider"], shown["trade_review"]["fallback"]) == ("openai", "none")
    assert not shown["strategy_check"]["locked"]


def test_previous_run_reservations_are_settled_visibly_at_startup(tmp_path):
    """Prompt 87 G22: a crashed run's reservations move into the ledger as an explained 'orphaned' entry."""
    from backend import database
    db = tmp_path / "orphans.sqlite3"
    database.migrate_database(db)
    ai_router.configure(db)
    try:
        assert ai_router._reserve(0.25) is not None and ai_router._reserve(0.5) is not None
        assert ai_router.settle_orphan_reservations() == 2
        [row] = usage_for("orphaned")
        assert (row["provider"], row["calls"], row["errors"]) == ("none", 0, 2)
        assert row["est_cost_usd"] == pytest.approx(0.75)
        assert ai_router.settle_orphan_reservations() == 0     # idempotent
        cap = ai_router.task_settings()["cap"]
        assert cap["spent_usd"] == pytest.approx(0.75)                              # still counted
        assert cap["settled_after_restart_usd"] == pytest.approx(0.75)              # and explained (AC-10)
    finally:
        ai_router.configure(None, memory=True)


def test_a_rate_limit_opens_the_breaker_only_as_long_as_openai_asked():
    """The SmokeTest's controlled 429 says Retry-After 2: the owner's retry after the shown wait must be allowed."""
    def transport(request, timeout):
        raise HTTPError(request.full_url, 429, "Too Many Requests", {"Retry-After": "2"},
                        BytesIO(b'{"error":{"code":"rate_limit_exceeded"}}'))

    ai_router.reset_breaker(ai_router.OPENAI)
    try:
        with patch("backend.decisions.urlopen", transport):
            with pytest.raises(decisions.ProviderFailure):
                decisions.ask_openai(SNAPSHOT, decisions._analyst_questions(False))
        state = ai_router.breaker_state(ai_router.OPENAI)
        assert state["open"] and state["reason"] == "rate_limit" and state["retry_in_s"] <= 2
        ai_router.reset_breaker(ai_router.OPENAI)
        ai_router.trip(ai_router.OPENAI, "rate_limit")                 # no hint: the doubling backoff still applies
        assert ai_router.breaker_state(ai_router.OPENAI)["retry_in_s"] == ai_router.SHORT_OPEN
    finally:
        ai_router.reset_breaker(ai_router.OPENAI)


def test_trade_review_payload_carries_no_book_or_personal_text():
    sent = []

    def transport(request, timeout):
        sent.append(json.loads(request.data))
        return BytesIO(json.dumps(answer({"paper_action": "wait"})).encode())

    book = "5e0c2a77-3d41-4b8e-9f16-2a7c9d8e1b30"
    snapshot = {"id": "s1", "facts": dict(facts(), account={"book": book, "cash": "1000", "shares": 0}),
                "news": [{"headline": "Write to owner@example.com about it", "url": "https://example.com/a"}]}
    with patch("backend.decisions.urlopen", transport):
        decisions.ask_openai(snapshot, decisions._analyst_questions(False), context={"proposal": "buy",
                                                                                      "book": book})
    text = json.dumps(sent[0])
    evidence = sent[0]["input"][0]["content"][0]["data"]
    assert evidence["snapshot_id"] == "s1" and evidence["account"] == {"cash": "1000", "shares": 0}
    assert book not in text and "owner@example.com" not in text and "book" not in evidence["review"]
    assert evidence["candle_timestamp"] == facts()["candle_timestamp"]      # timestamps are not masked


def test_analyzer_meters_and_sends_the_same_model(fake_openai, monkeypatch):
    monkeypatch.setattr(strategy_picker, "current_model", lambda: "gpt-discovered-unpriced")
    model, _ = asyncio.run(analyzer.ask_openai({"targets": []}))
    assert model == "gpt-discovered-unpriced" and fake_openai.calls == ["gpt-discovered-unpriced"]
    [row] = usage_for("analyzer")
    expected = ai_router.estimate_cost("gpt-discovered-unpriced", ai_router.Usage(900, 60))
    assert row["est_cost_usd"] == pytest.approx(expected) and expected > 0


def test_analyzer_sends_the_priced_token_bound_and_its_time_budget(fake_openai):
    """AC2-2: the router's third argument is seconds. The SDK output cap must be the integer token bound the router
    reserved for, and the time budget goes to the client timeout."""
    asyncio.run(analyzer.ask_openai({"targets": []}))
    [arguments] = fake_openai.arguments
    bound = ai_router.TASKS["analyzer"].max_tokens
    assert type(arguments["max_output_tokens"]) is int and arguments["max_output_tokens"] == bound == 4000
    [options] = fake_openai.options
    assert options["timeout"] == pytest.approx(analyzer.MODEL_TIMEOUT_SECONDS) and options["max_retries"] == 0


def test_analyzer_payload_is_sent_without_personal_text(fake_openai):
    payload = {"user_reasoning": {"untrusted": True, "text": "email me at owner@example.com, account id 12345678"},
               "targets": [{"index": 0, "target": {"symbol": "AAPL"}, "facts": {"price": {"last": 190.5}}}]}
    asyncio.run(analyzer.ask_openai(payload))
    [sent] = fake_openai.inputs
    assert "owner@example.com" not in sent and "12345678" not in sent and "190.5" in sent and "AAPL" in sent


def test_copied_credentials_never_reach_either_model_transport(fake_openai):
    """AC2-3: a credential in a recognizable format is masked even when it is not one of this install's settings."""
    copied = "sk-proj-fixture-only-123456789"
    labelled = ('token: synth-token-value-1 and {"password": "synth pass phrase"} and '
                "secret='synth quoted secret' and "
                r'{"password":"first \"quoted\" remainder-fixture-a"} and '       # AC4-1: escaped quotes are content
                r"{'secret':'one \'two\' remainder-fixture-b'}. "
                "Token: SOL gained 5% after the deal.\n"                        # AC4-3: a market label keeps its ticker
                'password="alpha beta truncated-fixture-c\n'                   # AC5-1: a quote that never closes
                '{"secret":"gamma delta truncated-fixture-d')
    hidden = ("synth-token-value-1", "synth pass phrase", "synth quoted secret", "remainder-fixture-a",
              "remainder-fixture-b", "truncated-fixture-c", "truncated-fixture-d")
    payload = {"user_reasoning": {"untrusted": True,
                                  "text": f"my old key {copied}, Bearer abcdefghijklmnop12345678. {labelled}"},
               "targets": [{"index": 0, "target": {"symbol": "AAPL261218C00190000"},
                            "facts": {"price": {"last": 190.5, "at": "2026-12-22T15:30:00Z"}}}]}
    asyncio.run(analyzer.ask_openai(payload))
    [sent] = fake_openai.inputs
    assert copied not in sent and "abcdefghijklmnop12345678" not in sent
    assert not any(value in sent for value in hidden)
    assert "Token: SOL gained 5% after the deal." in sent
    assert "AAPL261218C00190000" in sent and "2026-12-22T15:30:00Z" in sent and "190.5" in sent

    reviewed = []

    def transport(request, timeout):
        reviewed.append(request.data.decode())
        return BytesIO(json.dumps(answer({"paper_action": "wait"})).encode())

    snapshot = {"id": "s1", "facts": facts(), "news": [{"headline": f"Leaked {copied} on a forum. {labelled}",
                                                         "url": "u"}]}
    with patch("backend.decisions.urlopen", transport):
        decisions.ask_openai(snapshot, decisions._analyst_questions(False))
    assert copied not in reviewed[0] and facts()["candle_timestamp"] in reviewed[0]
    assert not any(value in reviewed[0] for value in hidden)
    assert "Token: SOL gained 5% after the deal." in reviewed[0]
