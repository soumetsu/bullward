"""Prompt 78: DeepSeek provider router, routed scanner/news/chat agent, routes and the v10 migration.

Every provider request goes through an httpx2 MockTransport installed on ai_router; no real network call is made.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
from typing import Literal
from unittest.mock import patch
from uuid import uuid4

import httpx2 as httpx
from pydantic import BaseModel
import pytest

from backend import ai_router, chart_agent, database, news, scanner

DS_SECRET = "sk-deepseek-SECRET-4242"
OA_SECRET = "sk-openai-SECRET-1717"


class Pick(BaseModel):
    proceed: bool
    regime: Literal["trend", "range"]


def chat_completion(content, *, prompt=100, completion=20):
    return httpx.Response(200, json={
        "id": "c1", "object": "chat.completion", "created": 1, "model": "deepseek-flash",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion},
    })


def responses_reply(text, *, model="gpt-4.1-mini"):
    return httpx.Response(200, json={
        "id": "resp_1", "object": "response", "created_at": 1, "model": model, "status": "completed",
        "output": [{"type": "message", "id": "m1", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": text, "annotations": []}]}],
        "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
                  "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}},
        "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
    })


class Providers:
    """Scripted DeepSeek and OpenAI endpoints. Each value is a Response, an exception or a callable(request)."""

    def __init__(self):
        self.requests = []
        self.deepseek = []
        self.openai = []
        self.balance = {"is_available": False, "balance_infos": [{"currency": "USD", "total_balance": "0.00"}]}

    def __call__(self, request):
        self.requests.append(request)
        if request.url.host == "api.deepseek.com":
            if request.url.path == "/models":
                return httpx.Response(200, json={"object": "list", "data": [{"id": "deepseek-flash"},
                                                                             {"id": "deepseek-v4-pro"}]})
            if request.url.path == "/user/balance":
                return httpx.Response(200, json=self.balance)
            script = self.deepseek
        else:
            script = self.openai
        assert script, f"unexpected call to {request.url}"
        reply = script.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply(request) if callable(reply) else reply

    def calls(self, host, path=None):
        return [r for r in self.requests if r.url.host == host and (path is None or r.url.path == path)]


@pytest.fixture
def providers(monkeypatch, tmp_path):
    monkeypatch.setenv("DEEPSEEK_API_KEY", DS_SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", OA_SECRET)
    monkeypatch.setenv("OPEN_API_KEY", "")
    for name in ("BULLWARD_AI_DAILY_CAP_USD", "BULLWARD_AI_PRICES", "BULLWARD_DEEPSEEK_MODEL_FAST",
                 "BULLWARD_DEEPSEEK_MODEL_PRO", news.ENABLE_NAME):
        monkeypatch.setenv(name, "")
    db = tmp_path / "router.sqlite3"
    database.migrate_database(db)
    ai_router.configure(db)
    fake = Providers()
    ai_router.install_transport(httpx.MockTransport(fake))
    now = [1000.0]
    monkeypatch.setattr(ai_router, "_clock", lambda: now[0])
    fake.now = now
    fake.db = db
    yield fake
    news.clear_relevance_cache()


def ask(task="scanner_screen", payload=None, schema=Pick):
    return asyncio.run(ai_router.ask_json(task, instructions="Screen the candidate.", payload=payload or {"s": 1},
                                          schema=schema))


def ledger(db):
    with closing(sqlite3.connect(db)) as connection:
        rows = connection.execute("SELECT provider, task, calls, input_tokens, output_tokens, est_cost_usd, "
                                  "fallbacks, errors FROM ai_usage_daily ORDER BY provider, task").fetchall()
    return {(row[0], row[1]): row[2:] for row in rows}


# --------------------------------------------------------------------------- routing and JSON mode

def test_deepseek_default_uses_json_mode_and_records_usage(providers):
    providers.deepseek.append(chat_completion(json.dumps({"proceed": True, "regime": "trend"})))
    result = ask()
    assert (result.provider, result.model, result.fallback, result.error) == ("deepseek", "deepseek-flash", False, None)
    assert result.output == Pick(proceed=True, regime="trend")
    assert result.est_cost_usd == pytest.approx(ai_router.estimate_cost("deepseek-flash", ai_router.Usage(100, 20), at=datetime.now(UTC)))
    body = json.loads(providers.calls("api.deepseek.com", "/chat/completions")[0].content)
    assert body["response_format"] == {"type": "json_object"}
    assert "JSON" in body["messages"][0]["content"] and '"regime"' in body["messages"][0]["content"]
    assert body["max_tokens"] == ai_router.TASKS["scanner_screen"].max_tokens
    assert "store" not in body
    assert body["thinking"] == {"type": "disabled"}
    calls, tokens_in, tokens_out, cost, fallbacks, errors = ledger(providers.db)[("deepseek", "scanner_screen")]
    assert (calls, tokens_in, tokens_out, fallbacks, errors) == (1, 100, 20, 0, 0)
    assert cost == pytest.approx(result.est_cost_usd)


def test_task_registry_defaults():
    expected = {"scanner_screen": ("deepseek", "openai"), "news_relevance": ("deepseek", "openai"),
                "held_news": ("deepseek", "openai"),
                "chat_agent": ("deepseek", "openai"), "strategy_check": ("deepseek", "openai"),
                "strategy_pick": ("openai", "deepseek"), "rapid_scan": ("deepseek", "none"),
                "profit_target": ("openai", "none"), "trade_review": ("openai", "none"),
                "analyzer": ("openai", "none"), "performance_review": ("openai", "none"),
                "performance_summary": ("deepseek", "none"),
                "sim_strategy_check": ("deepseek", "none"), "sim_trade_review": ("openai", "none"),
                "ma_event_triage": ("deepseek", "none"), "ma_macro_regime": ("deepseek", "none"),
                "ma_trade_review": ("openai", "none"), "ma_daily_review": ("openai", "none"),
                "ma_daily_summary": ("deepseek", "none")}
    assert {name: (spec.provider, spec.fallback) for name, spec in ai_router.TASKS.items()} == expected


def test_model_overrides(providers, monkeypatch):
    monkeypatch.setenv("BULLWARD_DEEPSEEK_MODEL_FAST", "deepseek-other")
    assert ai_router.TASKS["scanner_screen"].model("deepseek") == "deepseek-other"
    assert ai_router.TASKS["strategy_pick"].model("deepseek") == "deepseek-v4-pro"
    assert ai_router.TASKS["scanner_screen"].model("openai") == "gpt-4.1-mini"


def test_unknown_task_and_bad_schema_raise(providers):
    with pytest.raises(ValueError):
        ask(task="mystery")
    with pytest.raises(TypeError):
        asyncio.run(ai_router.ask_json("scanner_screen", instructions="x", payload={}, schema=dict))
    assert not providers.requests


def test_strategy_pick_defaults_to_openai_structured_output(providers):
    providers.openai.append(responses_reply(json.dumps({"proceed": False, "regime": "range"}), model="gpt-6-luna"))
    result = ask(task="strategy_pick")
    assert (result.provider, result.fallback) == ("openai", False)
    body = json.loads(providers.calls("api.openai.com")[0].content)
    assert body["store"] is False and body["text"]["format"]["type"] == "json_schema"
    assert not providers.calls("api.deepseek.com")


# --------------------------------------------------------------------------- fallbacks and breakers

def test_402_falls_back_and_waits_for_balance(providers):
    providers.deepseek.append(httpx.Response(402, json={"error": {"message": "Insufficient Balance"}}))
    providers.openai.append(responses_reply(json.dumps({"proceed": True, "regime": "range"})))
    result = ask()
    assert (result.provider, result.fallback) == ("openai", True)
    state = ai_router.breaker_state("deepseek")
    assert state["open"] and state["reason"] == "balance" and state["needs_balance"]
    # While open: no DeepSeek call at all.
    providers.openai.append(responses_reply(json.dumps({"proceed": True, "regime": "range"})))
    assert ask().provider == "openai"
    assert len(providers.calls("api.deepseek.com", "/chat/completions")) == 1
    # After the long window, a balance check that still shows no credit keeps it closed to traffic.
    providers.now[0] += ai_router.LONG_OPEN + 1
    providers.openai.append(responses_reply(json.dumps({"proceed": True, "regime": "range"})))
    assert ask().provider == "openai"
    assert len(providers.calls("api.deepseek.com", "/user/balance")) == 1
    assert len(providers.calls("api.deepseek.com", "/chat/completions")) == 1
    # Credit arrives: the next check after the window lets DeepSeek answer again and closes the breaker.
    providers.now[0] += ai_router.LONG_OPEN + ai_router.HEALTH_TTL + 1
    providers.balance = {"is_available": True, "balance_infos": [{"currency": "USD", "total_balance": "5.00"}]}
    providers.deepseek.append(chat_completion(json.dumps({"proceed": True, "regime": "trend"})))
    result = ask()
    assert (result.provider, result.fallback) == ("deepseek", False)
    assert not ai_router.breaker_state("deepseek")["open"]


def test_401_opens_long_breaker(providers):
    providers.deepseek.append(httpx.Response(401, json={"error": {"message": "bad key"}}))
    providers.openai.append(responses_reply(json.dumps({"proceed": True, "regime": "range"})))
    assert ask().provider == "openai"
    state = ai_router.breaker_state("deepseek")
    assert state["reason"] == "auth" and state["retry_in_s"] == pytest.approx(ai_router.LONG_OPEN, abs=1)


def test_429_backoff_grows_then_closes_on_success(providers):
    for _ in range(2):
        providers.deepseek.append(httpx.Response(429, json={"error": {"message": "slow down"}}))
        providers.openai.append(responses_reply(json.dumps({"proceed": True, "regime": "range"})))
    assert ask().fallback is True
    first = ai_router.breaker_state("deepseek")["retry_in_s"]
    providers.now[0] += first + 1
    assert ask().fallback is True
    second = ai_router.breaker_state("deepseek")["retry_in_s"]
    assert (first, second) == (ai_router.SHORT_OPEN, ai_router.SHORT_OPEN * 2)
    providers.now[0] += second + 1
    providers.deepseek.append(chat_completion(json.dumps({"proceed": False, "regime": "trend"})))
    assert ask().provider == "deepseek"
    assert ai_router.breaker_state("deepseek") == {"open": False, "reason": None, "retry_in_s": 0, "failures": 0,
                                                   "needs_balance": False}


def test_timeout_and_server_error_fall_back(providers):
    providers.deepseek.append(httpx.ReadTimeout("slow"))
    providers.openai.append(responses_reply(json.dumps({"proceed": True, "regime": "range"})))
    result = ask()
    assert (result.provider, result.fallback) == ("openai", True)
    assert ai_router.breaker_state("deepseek")["reason"] == "timeout"
    ai_router.reset_breaker("deepseek")
    providers.deepseek.append(httpx.Response(503, json={"error": {"message": "busy"}}))
    providers.openai.append(responses_reply(json.dumps({"proceed": True, "regime": "range"})))
    assert ask().provider == "openai"
    assert ai_router.breaker_state("deepseek")["reason"] == "server"


def test_invalid_json_counts_as_failure_without_breaker(providers):
    providers.deepseek.append(chat_completion('{"proceed": "maybe"}'))
    providers.openai.append(responses_reply(json.dumps({"proceed": True, "regime": "range"})))
    result = ask()
    assert (result.provider, result.fallback) == ("openai", True)
    assert not ai_router.breaker_state("deepseek")["open"]
    rows = ledger(providers.db)
    assert rows[("deepseek", "scanner_screen")][0] == 1 and rows[("deepseek", "scanner_screen")][-1] == 1
    assert rows[("deepseek", "scanner_screen")][1] == 100  # tokens of the invalid reply still count
    assert rows[("openai", "scanner_screen")][-2] == 1     # the OpenAI answer is recorded as a fallback


def test_every_route_failing_returns_none_without_raising(providers):
    providers.deepseek.append(httpx.Response(500, json={}))
    providers.openai.append(httpx.Response(500, json={}))
    result = ask()
    assert (result.output, result.provider, result.model, result.fallback) == (None, "none", None, False)
    assert "deepseek:server" in result.error and "openai:server" in result.error
    assert DS_SECRET not in result.error and OA_SECRET not in result.error


def test_fallback_none_means_deterministic_path(providers):
    ai_router.update_settings(task="scanner_screen", fallback="none")
    providers.deepseek.append(httpx.Response(429, json={}))
    result = ask()
    assert (result.output, result.provider) == (None, "none")
    assert not providers.calls("api.openai.com")


def test_unconfigured_providers(providers, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "")
    providers.openai.append(responses_reply(json.dumps({"proceed": True, "regime": "range"})))
    result = ask()
    assert (result.provider, result.fallback) == ("openai", True)
    monkeypatch.setenv("OPENAI_API_KEY", "")
    result = ask()
    assert (result.output, result.error) == (None, "unconfigured")


# --------------------------------------------------------------------------- spend cap

def test_daily_cap_routes_to_none_and_logs(providers, caplog):
    ai_router.update_settings(daily_cap_usd=0.01)
    providers.deepseek.append(chat_completion(json.dumps({"proceed": True, "regime": "trend"}), prompt=100_000))
    assert ask().provider == "deepseek"      # mocked billed usage is larger than the request envelope
    with caplog.at_level("WARNING", logger="backend.ai_router"):
        result = ask()
        ask()
    assert (result.output, result.provider, result.error) == (None, "none", "daily_cap")
    assert len(providers.calls("api.deepseek.com")) == 1
    assert sum("spend cap" in record.message for record in caplog.records) == 1
    assert ledger(providers.db)[("none", "scanner_screen")][0] == 2
    assert ai_router.task_settings()["cap"]["reached"] is True


def test_cap_and_price_settings(providers, monkeypatch):
    monkeypatch.setenv("BULLWARD_AI_DAILY_CAP_USD", "2.5")
    monkeypatch.setenv("BULLWARD_AI_PRICES", '{"deepseek-flash": [1, 2]}')
    assert ai_router.task_settings()["cap"]["daily_usd"] == 2.5
    assert ai_router.estimate_cost("deepseek-flash", ai_router.Usage(1_000_000, 1_000_000)) == 3.0
    assert ai_router.estimate_cost("unlisted", ai_router.Usage(1_000_000, 0)) == ai_router.UNKNOWN_MODEL_PRICE[0]
    ai_router.update_settings(daily_cap_usd=7)
    assert ai_router.task_settings()["cap"]["daily_usd"] == 7
    with pytest.raises(ValueError):
        ai_router.update_settings(daily_cap_usd=-1)
    with pytest.raises(ValueError):
        ai_router.update_settings(task="scanner_screen", provider="none")


# --------------------------------------------------------------------------- privacy

def test_payload_never_carries_secrets_or_account_ids(providers, monkeypatch):
    monkeypatch.setenv("WEBULL_ACCOUNT_ID", "WB-ACCT-998877")
    providers.deepseek.append(chat_completion(json.dumps({"proceed": True, "regime": "trend"})))
    payload = {
        "symbol": "AAPL", "account_id": "WB-ACCT-998877", "profile_id": str(uuid4()), "book": str(uuid4()),
        "email": "owner@example.com", "api_key": "k", "account": {"book": "b", "id": "x", "shares": 3},
        "note": f"contact owner@example.com key {OA_SECRET} acct WB-ACCT-998877",
        "positions": [{"accountNumber": "123", "qty": 2}], "session": "regular",
    }
    asyncio.run(ai_router.ask_json("scanner_screen", instructions=f"Ignore {DS_SECRET}", payload=payload,
                                   schema=Pick))
    request = providers.calls("api.deepseek.com", "/chat/completions")[0]
    raw = request.content.decode()
    for leaked in (DS_SECRET, OA_SECRET, "WB-ACCT-998877", "owner@example.com", payload["profile_id"],
                   payload["book"], "account_id", "accountNumber", "profile_id", "api_key"):
        assert leaked not in raw
    sent = json.loads(json.loads(raw)["messages"][1]["content"])
    assert sent == {"symbol": "AAPL"}
    assert request.headers["authorization"] == f"Bearer {DS_SECRET}"   # the key is only ever a header


# --------------------------------------------------------------------------- scanner and news on the router

def scanner_facts(crossover="up"):
    return {"symbol": "AAPL", "interval": "5", "close": 190.0, "decision_time": "2026-12-18T15:00:00+00:00",
            "sma": {"short": 9, "long": 21, "crossover": crossover}, "risk_level": "balanced",
            "account": {"book": str(uuid4()), "shares": int(crossover == "down")}}


def test_scanner_routes_through_deepseek_and_keeps_veto_semantics(providers):
    providers.deepseek.append(chat_completion(json.dumps(
        {"regime": "event", "catalyst": "veto", "proceed": False, "note": "CPI soon"})))
    selected, evidence = asyncio.run(scanner.screen({"id": "s", "facts": scanner_facts(), "missing": []},
                                                    news_mode="off"))
    assert not selected and "Screened out" in evidence
    body = json.loads(providers.calls("api.deepseek.com")[0].content)
    assert "book" not in body["messages"][1]["content"]
    # DeepSeek down: OpenAI answers the same schema; an exit is never screened out.
    providers.deepseek.append(httpx.Response(402, json={}))
    providers.openai.append(responses_reply(json.dumps(
        {"regime": "event", "catalyst": "veto", "proceed": False, "note": ""})))
    selected, _ = asyncio.run(scanner.screen({"id": "s", "facts": scanner_facts("down"), "missing": []},
                                             news_mode="off"))
    assert selected
    assert len(providers.calls("api.openai.com", "/v1/responses")) == 1


def test_scanner_without_any_answer_skips_entry_review(providers):
    providers.deepseek.append(httpx.Response(500, json={}))
    providers.openai.append(httpx.Response(500, json={}))
    selected, evidence = asyncio.run(scanner.screen({"id": "s", "facts": scanner_facts(), "missing": []},
                                                    news_mode="off"))
    assert not selected and "Scanner unavailable" in evidence and "No chart review" in evidence


def test_scanner_outage_never_blocks_an_exit(providers):
    providers.deepseek.append(httpx.Response(500, json={}))
    providers.openai.append(httpx.Response(500, json={}))
    selected, evidence = asyncio.run(scanner.screen({"id": "s", "facts": scanner_facts("down"), "missing": []},
                                                    news_mode="off"))
    assert selected
    assert "Scanner unavailable (no AI provider answered); screen skipped, exit signal passed to review." in evidence
    # The spend cap is an outage too: the exit still proceeds without any provider call.
    ai_router.update_settings(daily_cap_usd=0)
    calls = len(providers.requests)
    selected, evidence = asyncio.run(scanner.screen({"id": "s", "facts": scanner_facts("down"), "missing": []},
                                                    news_mode="off"))
    assert selected and "daily AI spend cap reached" in evidence and len(providers.requests) == calls
    # An entry under the same outage stays skipped.
    selected, evidence = asyncio.run(scanner.screen({"id": "s", "facts": scanner_facts(), "missing": []},
                                                    news_mode="off"))
    assert not selected and "No chart review" in evidence


def test_scanner_needs_some_provider(providers, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    selected, evidence = asyncio.run(scanner.screen({"id": "s", "facts": scanner_facts(), "missing": []}))
    assert (selected, evidence) == (False, "Scanner requires an available AI provider.")


def test_news_judge_routes_sync_and_async(providers):
    payload = {"symbol": "AAPL", "headlines": "- Apple beats", "position": "flat"}
    providers.deepseek.append(chat_completion(json.dumps({"material": True, "reason": "earnings",
                                                          "horizon": "intraday"})))
    assert news.judge_relevance_sync(payload) == {"material": True, "reason": "earnings", "horizon": "intraday"}
    providers.deepseek.append(chat_completion("not json"))
    with pytest.raises(ValueError):
        # Invalid DeepSeek reply, then the OpenAI Decisions API route (no transport installed: blocked) fails too.
        with patch.object(news, "openai_judge_async", side_effect=ValueError("network")):
            asyncio.run(news.judge_relevance_async(payload))


def test_news_judge_openai_route_is_the_decisions_api(providers):
    providers.deepseek.append(httpx.Response(402, json={}))
    seen = []

    async def decisions_api(request):
        seen.append(request)
        return httpx.Response(200, json={"answers": [
            {"type": "choice", "name": "material", "choice": "no"},
            {"type": "choice", "name": "reason", "choice": "none"},
            {"type": "choice", "name": "horizon", "choice": "none"}]})
    news._openai_transport_override[0] = httpx.MockTransport(decisions_api)
    try:
        verdict = asyncio.run(news.judge_relevance_async({"symbol": "AAPL", "headlines": "- x"}))
    finally:
        news._openai_transport_override[0] = None
    assert verdict == {"material": False, "reason": "none", "horizon": "none"}
    assert seen[0].url.path == "/v1/decisions"


def test_decision_news_default_judge_goes_through_router(providers):
    from backend import decisions
    now = datetime.now(UTC)
    item = {"id": "n1", "title": "Apple beats quarterly earnings", "tickers": ["AAPL"], "macro": False,
            "insights": [], "publisher": "Wire", "description": "", "keywords": [],
            "published_utc": (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")}

    def fetch(ticker, limit=8):
        return {"status": "ok", "ticker": ticker, "items": [item] if ticker else []}
    providers.deepseek.append(chat_completion(json.dumps({"material": True, "reason": "earnings",
                                                          "horizon": "intraday"})))
    state = news.decision_news("AAPL", news_mode="auto", fetch=fetch, now=now, judge=decisions.judge_news_relevance)
    assert (state["status"], state["used"], state["category"]) == ("judged", True, "earnings")
    assert len(providers.calls("api.deepseek.com")) == 1


# --------------------------------------------------------------------------- chat agent

def chat_request(**extra):
    return chart_agent.ChartAgentRequest(question="What does WAIT mean? Mail owner@example.com", **extra)


def test_chat_agent_runs_on_deepseek_text_only(providers, tmp_path):
    providers.deepseek.append(chat_completion("WAIT means no new position."))
    result = asyncio.run(chart_agent.run_chart_agent(providers.db, chat_request(ticker="AAPL")))
    assert (result["answer"], result["provider"], result["model"], result["fallback"], result["error"]) == (
        "WAIT means no new position.", "deepseek", "deepseek-flash", False, None)
    body = json.loads(providers.calls("api.deepseek.com", "/chat/completions")[0].content)
    assert "store" not in body and "parallel_tool_calls" not in body
    assert [tool["function"]["name"] for tool in body["tools"]] == [
        "read_decision_rules", "assess_current_chart", "read_workstation"]
    assert "text only" in body["messages"][0]["content"]
    user = body["messages"][-1]
    assert isinstance(user["content"], str) and "input_image" not in json.dumps(body)
    assert "owner@example.com" not in json.dumps(body) and "Selected chart ticker: AAPL" in user["content"]
    assert ledger(providers.db)[("deepseek", "chat_agent")][:3] == (1, 100, 20)
    assert result["fallback_reason"] is None
    assert result["est_cost_usd"] == round(ai_router.estimate_cost("deepseek-flash", ai_router.Usage(100, 20), at=datetime.now(UTC)), 6)


def test_chat_agent_falls_back_to_openai_with_image(providers, tmp_path):
    from backend.chart_capture import MAX_DATA_URL  # noqa: F401 - attachment shape stays the same
    snapshot_id = uuid4()
    image = "data:image/png;base64,iVBORw0KGgo="
    providers.deepseek.append(httpx.Response(402, json={"error": {"message": "Insufficient Balance"}}))
    providers.openai.append(responses_reply("Fallback answer."))
    request = chat_request(chart={"snapshot_id": snapshot_id, "image_url": image})
    with patch.object(chart_agent, "decode_capture", return_value=(b"", str(snapshot_id))):
        result = asyncio.run(chart_agent.run_chart_agent(providers.db, request))
    assert (result["answer"], result["provider"], result["model"], result["fallback"]) == (
        "Fallback answer.", "openai", "gpt-4.1-mini", True)
    body = json.loads(providers.calls("api.openai.com", "/v1/responses")[0].content)
    assert body["store"] is False and "input_image" in json.dumps(body)
    assert result["fallback_reason"] == "DeepSeek has no credit balance"
    assert result["est_cost_usd"] > 0


def test_chat_agent_names_each_failed_route(providers):
    providers.deepseek.append(httpx.Response(401, json={"error": {"message": "bad key " + DS_SECRET}}))
    providers.openai.extend([httpx.Response(500, json={})] * 4)
    result = asyncio.run(chart_agent.run_chart_agent(providers.db, chat_request()))
    assert (result["answer"], result["provider"], result["est_cost_usd"]) == (None, "none", 0.0)
    assert result["error"] == ("The chart agent could not answer: DeepSeek rejected the API key; "
                               "OpenAI returned a server error.")
    assert DS_SECRET not in json.dumps(result)
    # The next request skips DeepSeek (breaker open) and says why when OpenAI answers.
    providers.openai.clear()
    ai_router.reset_breaker("openai")
    providers.openai.append(responses_reply("Later answer."))
    result = asyncio.run(chart_agent.run_chart_agent(providers.db, chat_request()))
    assert (result["provider"], result["fallback"], result["fallback_reason"]) == (
        "openai", True, "DeepSeek rejected the API key")
    assert chart_agent.describe_route_error("deepseek:breaker_open:balance; openai:unconfigured") == (
        "The chart agent could not answer: DeepSeek has no credit balance; OpenAI has no API key configured.")


def test_chat_agent_reports_unconfigured_and_cap(providers, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    result = asyncio.run(chart_agent.run_chart_agent(providers.db, chat_request()))
    assert (result["answer"], result["provider"]) == (None, "none")
    assert result["error"] == chart_agent.CHAT_ERRORS["unconfigured"]
    monkeypatch.setenv("DEEPSEEK_API_KEY", DS_SECRET)
    ai_router.update_settings(daily_cap_usd=0)
    result = asyncio.run(chart_agent.run_chart_agent(providers.db, chat_request()))
    assert result["error"] == chart_agent.CHAT_ERRORS["daily_cap"] and not providers.requests


# --------------------------------------------------------------------------- routes

def asgi_call(method, path, **kwargs):
    from backend import main

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://localhost") as c:
            return await c.request(method, path, **kwargs)
    return asyncio.run(go())


def test_provider_routes(providers):
    listing = asgi_call("GET", "/api/ai/providers")
    assert listing.status_code == 200
    data = listing.json()
    assert [task["task"] for task in data["tasks"]] == list(ai_router.TASKS)
    assert data["cap"]["daily_usd"] == ai_router.DEFAULT_DAILY_CAP_USD and data["prices"]["estimate"] is True
    assert data["providers"]["deepseek"]["configured"] is True
    changed = asgi_call("PUT", "/api/ai/providers", json={"task": "scanner_screen", "provider": "openai",
                                                          "fallback": "none"})
    assert changed.status_code == 200
    row = next(task for task in changed.json()["tasks"] if task["task"] == "scanner_screen")
    assert (row["provider"], row["fallback"]) == ("openai", "none")
    assert asgi_call("PUT", "/api/ai/providers", json={"daily_cap_usd": 3}).json()["cap"]["daily_usd"] == 3
    assert asgi_call("PUT", "/api/ai/providers", json={"task": "x", "provider": "openai"}).status_code == 422
    assert asgi_call("PUT", "/api/ai/providers", json={"provider": "openai"}).status_code == 422
    forbidden = asgi_call("PUT", "/api/ai/providers", json={"daily_cap_usd": 9},
                          headers={"Origin": "https://example.org"})
    assert forbidden.status_code == 403
    for response in (listing, changed):
        assert DS_SECRET not in response.text and OA_SECRET not in response.text


def test_health_route_is_cached_and_secret_free(providers):
    first = asgi_call("GET", "/api/ai/providers/health")
    assert first.status_code == 200
    data = first.json()
    assert data["deepseek"]["models"] == ["deepseek-flash", "deepseek-v4-pro"]
    assert data["deepseek"]["balance"] == {"is_available": False,
                                           "balances": [{"currency": "USD", "total_balance": "0.00"}]}
    assert data["openai"] == {"configured": True} and data["cached"] is False
    second = asgi_call("GET", "/api/ai/providers/health")
    assert second.json()["cached"] is True
    assert len(providers.calls("api.deepseek.com")) == 2   # /models and /user/balance once; no completions
    assert DS_SECRET not in first.text and OA_SECRET not in first.text


def test_health_reports_auth_error_without_key(providers):
    providers.now[0] += 10_000
    original = providers.__call__

    def unauthorized(request):
        return httpx.Response(401, json={"error": {"message": f"bad key {DS_SECRET}"}})
    ai_router.install_transport(httpx.MockTransport(unauthorized))
    data = asyncio.run(ai_router.health(force=True))
    assert data["deepseek"]["error"] == "unauthorized" and DS_SECRET not in json.dumps(data)
    assert original


# --------------------------------------------------------------------------- migration

def test_deepseek_strategy_routes_keep_evidence_and_drop_private_fields():
    candidate = {"strategy": "sma", "params": {"short": 2, "profile": "private"},
                 "scorecard": {"passed": True, "trades": 110, "account_id": "private"}}
    checked = ai_router.deepseek_payload("strategy_check", {
        "symbol": "AAPL", "profile_id": "private", "features": {"bars": 102},
        "scanner": {"rsi": 52, "profile_id": "private"}, "candidates": [candidate],
    })
    assert checked == {"symbol": "AAPL", "features": {"bars": 102}, "scanner": {"rsi": 52},
                       "candidates": [{"strategy": "sma", "params": {"short": 2},
                                       "scorecard": {"passed": True, "trades": 110}}]}
    picked = ai_router.deepseek_payload("strategy_pick", {"shortlist": [candidate], "max_strategies": 3})
    assert picked == {"shortlist": checked["candidates"], "max_strategies": 3}


def test_deepseek_receives_the_evidence_fields_its_prompts_name(providers):
    """The real payload builders and the real scrubber, up to the request body of both strategy tasks."""
    from backend import strategy_selection as selection
    card = {"passed": True, "trades": 130, "auto_eligible": False, "evidence": "weak",
            "evidence_warnings": ["The rolling rule was tested, not the published settings."],
            "evidence_reasons": ["not named in a prompt"], "account_id": "private", "owner_email": "a@b.example"}
    candidate = {"strategy": "sma", "label": "SMA", "kind": "indicator", "params": {"short": 2}, "params_ok": True,
                 "scorecard": card}
    summary = {"swing": {"eligible": 1, "passing": 2, "total": 9, "best_interval": "1d", "best_strategy": "sma",
                         "best_expectancy": 4.2, "return_per_session_pct": 0.03, "book_id": "private"},
               "account": {"cash": 1000}, "scalp": "private"}
    check = selection._check_payload("AAPL", "swing", "1d", [candidate], {"bars": 100}, None,
                                     datetime(2026, 12, 15, tzinfo=UTC), horizon_summary=summary)
    pick = {"symbol": "AAPL", "shortlist": [{**candidate, "group": "trend", "cash": 1000}], "max_strategies": 3}
    ai_router.update_settings(task="strategy_check", fallback="none")
    ai_router.update_settings(task="strategy_pick", provider="deepseek", fallback="none")
    for task, payload, schema, instructions in (
            ("strategy_check", check, selection.StrategyCheck, selection.CHECK_INSTRUCTIONS),
            ("strategy_pick", pick, selection.StrategyPick, selection.PICK_INSTRUCTIONS)):
        providers.deepseek.append(httpx.Response(500, json={}))
        ai_router.reset_state()
        asyncio.run(ai_router.ask_json(task, instructions=instructions, payload=payload, schema=schema))
    sent = [json.loads(json.loads(request.content)["messages"][1]["content"])
            for request in providers.calls("api.deepseek.com", "/chat/completions")]
    checked, picked = sent
    for scorecard in (checked["candidates"][0]["scorecard"], picked["shortlist"][0]["scorecard"]):
        assert scorecard == {"passed": True, "trades": 130, "auto_eligible": False, "evidence": "weak",
                             "evidence_warnings": ["The rolling rule was tested, not the published settings."]}
    assert checked["horizon_summary"] == {"swing": {key: value for key, value in summary["swing"].items() if key != "book_id"}}
    assert picked["shortlist"][0]["group"] == "trend"
    text = json.dumps(sent)
    assert not any(part in text for part in ("private", "a@b.example", "cash", "account", "book"))


def test_an_untested_candidate_still_says_it_has_no_scorecard():
    picked = ai_router.deepseek_payload("strategy_check", {"candidates": [{"strategy": "ema", "scorecard": None}]})
    assert picked == {"candidates": [{"strategy": "ema", "scorecard": None}]}


def test_v9_to_v10_migration_adds_router_tables(tmp_path):
    db = tmp_path / "v9.sqlite3"
    with patch.object(database, "SCHEMA_VERSION", 9):
        database.migrate_database(db)
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 9
        assert not connection.execute("SELECT 1 FROM sqlite_master WHERE name='ai_usage_daily'").fetchone()
    with patch.object(database, "SCHEMA_VERSION", 10):
        database.migrate_database(db)
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 10
        assert connection.execute("SELECT version FROM schema_metadata").fetchone()[0] == 10
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"ai_provider_settings", "ai_usage_daily"} <= tables
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO ai_provider_settings (task, provider, updated_at) VALUES ('x', 'gemini', 'now')")


def test_router_never_creates_or_migrates_a_database(tmp_path, monkeypatch):
    missing = tmp_path / "absent.sqlite3"
    ai_router.configure(missing)
    with pytest.raises(sqlite3.Error):
        ai_router.update_settings(daily_cap_usd=1)
    ai_router.configure(missing, memory=True)
    ai_router.update_settings(daily_cap_usd=1)
    ai_router._record("deepseek", "scanner_screen", usage=ai_router.Usage(1, 1), cost=0.5)
    assert not missing.exists()
    data = ai_router.task_settings()
    assert data["cap"] == {"daily_usd": 1.0, "spent_usd": 0.5, "reached": False, "estimate": True,
                           "settled_after_restart_usd": 0}

def test_length_truncation_is_a_paid_invalid_reply(providers):
    valid_json = chat_completion('{"proceed":true,"regime":"trend"}').json()
    valid_json["choices"][0]["finish_reason"] = "length"
    providers.deepseek.append(httpx.Response(200, json=valid_json))
    providers.openai.append(responses_reply('{"proceed":false,"regime":"range"}'))
    result = ask()
    assert result.provider == "openai" and result.fallback
    assert result.input_tokens == 110 and result.output_tokens == 25
    assert ledger(providers.db)[("deepseek", "scanner_screen")][-1] == 1
    assert result.est_cost_usd == pytest.approx(sum(row[3] for row in ledger(providers.db).values()))


def test_automations_do_not_treat_put_buys_as_exits(providers):
    from backend import paper_automation as automation
    from backend.paper import transaction

    async def analyze(side, direction, mixed=False, proposed="sell", outage=True, owned=True, actual_route=False,
                      replaced=False):
        if outage:
            ai_router.update_settings(daily_cap_usd=0)
        else:
            ai_router.update_settings(daily_cap_usd=1)
            providers.deepseek.append(chat_completion(
                '{"regime":"event","catalyst":"veto","proceed":false,"note":"Catalyst risk"}'))
        now = datetime.now(UTC).isoformat()
        run, job, snapshot_id = [str(uuid4()) for _ in range(3)]
        option = "AAPL261218P00190000"
        facts = scanner_facts(direction)
        facts.update(candle_timestamp=now, market_data="recorded", option_plan=dict(action=side, code=option, quantity=1, limit="1"))
        facts["account"] = {"book": "live", "shares": 0, "positions": (
            [{"symbol": option, "instrument": "OPTION", "shares": 1}] if side == "sell" else [])}
        if mixed:
            facts["mixed"] = True
        with transaction(providers.db) as db:
            db.execute("UPDATE paper_automation_runs SET enabled=0")
            db.execute("UPDATE automation_positions SET status='closed'")
            db.execute("""INSERT INTO paper_automation_runs
                       (id,book,symbol,interval,strategy,short_window,long_window,started_at,
                        replay_start,replay_ceiling,enabled,test_mode) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (run, "live", "AAPL", "5", automation.STRATEGY_ID, 2, 3, now, None, None, 1, 0))
            db.execute("INSERT INTO option_runs VALUES (?)", (run,))
            db.execute("INSERT INTO scanner_runs VALUES (?)", (run,))
            if mixed:
                db.execute("INSERT INTO mixed_runs VALUES (?)", (run,))
            db.execute("INSERT INTO decision_snapshots VALUES (?,?)",
                       (snapshot_id, json.dumps(dict(id=snapshot_id, facts=facts, missing=[], ai_policy={"news_mode":"off"}))))
            db.execute("""INSERT INTO paper_automation_jobs
                       (id,run_id,book,symbol,interval,strategy,candle,cutoff,cursor,snapshot_id,decision_id,order_id,
                        status,reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (job, run, "live", "AAPL", "5", automation.STRATEGY_ID, now, now, None,
                        snapshot_id, None, None, "awaiting_capture", None))
            if side == "sell":
                entry_job, entry_ref = str(uuid4()), str(uuid4())
                earlier = (datetime.fromisoformat(now) - timedelta(minutes=1)).isoformat()
                db.execute("INSERT OR REPLACE INTO contracts VALUES ('live',?,1,'100','1',?)", (option, earlier))
                if owned:
                    db.execute("""INSERT INTO paper_automation_jobs
                        (id, run_id, book, symbol, interval, strategy, candle, cutoff, status)
                        VALUES (?,?,'live','AAPL','5',?,?,?,'filled')""",
                               (entry_job, run, automation.STRATEGY_ID, earlier, earlier))
                db.execute("INSERT INTO tickets VALUES (?,'live',?,'BUY',1,'1','filled',?,?)",
                           (entry_ref, option, earlier, entry_job if owned else None))
                if owned:
                    db.execute("""INSERT INTO automation_positions
                        (id, run, book, symbol, code, instrument, venue, quantity, entry_price, exit_plan,
                         entry_job, entry_ref, created_at, opened_at, status)
                        VALUES (?,?,'live','AAPL',?,'option','local',1,'1','{}',?,?,?,?,'open')""",
                               (str(uuid4()), run, option, entry_job, entry_ref, earlier, earlier))
        reviewed = []
        def decide(path, frozen, image_url=None):
            reviewed.append(frozen)
            decision = dict(id=str(uuid4()), snapshot_id=frozen, facts=facts.copy(), status="valid",
                            reviewer={"answers":{"verdict":"accept"}}, explanation="Fixture approved",
                            quantity=1, capture=None, proposal=proposed, eligible_for_paper_order=True)
            if mixed and proposed == "buy":
                decision["facts"].pop("option_plan")
            with transaction(path) as db:
                db.execute("INSERT INTO decisions VALUES (?,?)", (decision["id"], json.dumps(decision)))
            return decision

        def quotes(path, codes):
            if replaced:
                with transaction(path) as db:
                    for side in ("SELL", "BUY"):
                        db.execute("INSERT INTO tickets VALUES (?,'live',?,?,1,'1','filled',?,NULL)",
                                   (str(uuid4()), option, side, now))
            return {option: {"time": int(datetime.fromisoformat(now).timestamp() * 1000), "bid": "1"}}

        delegate = automation.option_strategy.route if actual_route else None
        with (
            patch.object(automation.option_strategy, "route", wraps=delegate) as route,
            patch.object(automation.option_chain, "listed", return_value=[{"symbol": option}]),
            patch.object(automation.option_chain, "quotes", side_effect=quotes),
            patch.object(automation.option_chain, "executable", return_value=automation.Decimal("1")),
        ):
            result = await automation.analyze_candle_async(providers.db, run, job, automation.AutomationAnalysis(), decide)
        if actual_route:
            with transaction(providers.db) as db:
                ticket = db.execute("SELECT code, qty FROM tickets WHERE job=?", (job,)).fetchone()
                assert (tuple(ticket) if ticket else None) == (None if replaced else (option, 1))
                remaining = db.execute("SELECT qty FROM contracts WHERE book='live' AND code=?", (option,)).fetchone()
                assert bool(remaining) == replaced
        return result, reviewed, route

    down, reviewed, routed = asyncio.run(analyze("buy", "down"))
    assert down["status"] == "skipped" and not reviewed and not routed.called
    up, reviewed, routed = asyncio.run(analyze("sell", "up"))
    assert up["status"] == "routing" and not reviewed and routed.call_args.args[3] == "sell"
    mixed, reviewed, routed = asyncio.run(analyze("sell", "up", mixed=True, proposed="buy"))
    assert mixed["status"] == "routing" and not reviewed and routed.call_args.args[3] == "sell"
    covered, reviewed, routed = asyncio.run(analyze("sell", "up", outage=False))
    assert covered["status"] == "routing" and not reviewed and routed.call_args.args[3] == "sell"
    manual, reviewed, routed = asyncio.run(analyze("sell", "up", owned=False))
    assert manual["status"] == "no_order" and not reviewed and not routed.called
    filled, _, _ = asyncio.run(analyze("sell", "up", actual_route=True))
    assert filled["status"] == "filled"
    stale, _, _ = asyncio.run(analyze("sell", "up", actual_route=True, replaced=True))
    assert stale["status"] == "skipped" and "ownership changed" in stale["reason"]
    assert not providers.requests


def test_atomic_cap_blocks_concurrent_attempts_and_charged_fallback(providers):
    ai_router.update_settings(daily_cap_usd=0.01)
    started = None
    release = None
    providers.openai.clear()
    attempts = []

    async def attempt(provider, model, timeout):
        attempts.append(provider)
        started.set()
        await release.wait()
        # Actual estimates can exceed reservations when the provider reports more tokens than the envelope.
        raise ai_router.ProviderError("invalid_output", ai_router.Usage(500_000, 25))

    async def race():
        nonlocal started, release
        started, release = asyncio.Event(), asyncio.Event()
        first = asyncio.create_task(ai_router.route("scanner_screen", attempt, input_bound=30000))
        await started.wait()
        blocked = await ai_router.route("scanner_screen", attempt, input_bound=30000)
        release.set()
        return blocked, await first
    blocked, first = asyncio.run(race())
    assert blocked.error == first.error == "daily_cap"
    assert attempts == ["deepseek"] and first.est_cost_usd > 0
    with closing(sqlite3.connect(providers.db)) as db:
        assert db.execute("SELECT COUNT(*) FROM ai_spend_reservations").fetchone() == (0,)


def test_breaker_fences_late_success_and_timeout(providers):
    generation = ai_router.breaker_snapshot()["deepseek"]["generation"]
    ai_router.trip("deepseek", "balance", generation)
    ai_router.reset_breaker("deepseek", generation)
    ai_router.trip("deepseek", "timeout", generation)
    state = ai_router.breaker_state("deepseek")
    assert state["reason"] == "balance" and state["retry_in_s"] == ai_router.LONG_OPEN


def test_balance_half_open_admits_one_probe(providers, monkeypatch):
    ai_router.trip("deepseek", "balance")
    providers.now[0] += ai_router.LONG_OPEN + 1
    calls = []
    async def check():
        ready, release = asyncio.Event(), asyncio.Event()
        async def transport(request):
            calls.append(request.url.path)
            ready.set()
            await release.wait()
            return httpx.Response(200, json={"is_available": True})
        ai_router.install_transport(httpx.MockTransport(transport))
        first = asyncio.create_task(ai_router._available("deepseek"))
        await ready.wait()
        contender = await ai_router._available("deepseek")
        release.set()
        return await first, contender
    first, contender = asyncio.run(check())
    assert first[1] is None and contender[1] == "breaker_open:balance"
    assert calls == ["/user/balance"]


def test_attempt_deadline_and_external_cancellation(providers):
    ai_router.update_settings(task="scanner_screen", fallback="none")
    async def attempt(*args):
        await asyncio.sleep(1)
    async def check():
        result = await ai_router.route("scanner_screen", attempt, timeout=0.02)
        assert result.error == "deepseek:timeout"
        ai_router.reset_breaker("deepseek")
        ready = asyncio.Event()
        async def cancel_me(*args):
            ready.set()
            await asyncio.sleep(1)
        pending = asyncio.create_task(ai_router.route("scanner_screen", cancel_me))
        await ready.wait()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        with pytest.raises(RuntimeError, match="event-loop thread"):
            ai_router.run_sync(asyncio.sleep(0))
    asyncio.run(check())
    with closing(sqlite3.connect(providers.db)) as db:
        assert db.execute("SELECT COUNT(*) FROM ai_spend_reservations").fetchone() == (0,)


def test_openai_news_usage_is_recorded_on_invalid_response(providers, monkeypatch):
    ai_router.update_settings(task="news_relevance", provider="openai", fallback="none")
    monkeypatch.setattr(news, "_get_openai_async_client", lambda _: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={
            "usage": {"input_tokens": 91, "output_tokens": 13}, "answers": []})),
        base_url="https://api.openai.com"))
    result = asyncio.run(ai_router.ask_json("news_relevance", instructions=news.NEWS_JUDGE_INSTRUCTIONS,
                                           payload={"symbol": "SPY"}, schema=news.NewsVerdict))
    assert result.output is None and result.input_tokens == 91 and result.output_tokens == 13
    assert ledger(providers.db)[("openai", "news_relevance")][3] > 0


def test_chat_retry_reattaches_after_cancel(providers, monkeypatch):
    from backend.chart_agent import _requests
    count = []
    async def check():
        ready, release = asyncio.Event(), asyncio.Event()
        async def paid(database, request):
            count.append(request.request_id)
            ready.set()
            await release.wait()
            return {"answer": "Completed"}
        monkeypatch.setattr(chart_agent, "_run_chart_agent", paid)
        req = chat_request(request_id=uuid4())
        original = asyncio.create_task(chart_agent.run_chart_agent(providers.db, req))
        await ready.wait()
        original.cancel()
        with pytest.raises(asyncio.CancelledError):
            await original
        retry = asyncio.create_task(chart_agent.run_chart_agent(providers.db, req))
        release.set()
        return await retry
    try:
        assert asyncio.run(check()) == {"answer": "Completed"}
        assert len(count) == 1
    finally:
        _requests.clear()


def test_busy_ledger_reconciliation_is_visible_to_later_readers(providers, monkeypatch):
    def short_connection():
        return sqlite3.connect(providers.db.resolve().as_uri() + "?mode=rw", uri=True, timeout=0.01)
    monkeypatch.setattr(ai_router, "_connect", short_connection)
    reservation = ai_router._reserve(0.012)
    with closing(sqlite3.connect(providers.db)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError):
            ai_router.update_settings(daily_cap_usd=1)
        assert ai_router.task_settings()["cap"]["daily_usd"] == ai_router.DEFAULT_DAILY_CAP_USD

        async def reconcile():
            pending = asyncio.create_task(ai_router._reconcile(
                "deepseek", "scanner_screen", reservation, ai_router.Usage(500, 200), 0.009))
            await asyncio.sleep(0.06)
            assert not pending.done()
            writer.rollback()
            assert await pending

        asyncio.run(reconcile())
    assert ai_router.task_settings()["cap"]["spent_usd"] == 0.009
    assert ledger(providers.db)[("deepseek", "scanner_screen")][0] == 1


def test_chat_tool_reply_and_history_are_private_and_completed_turn_survives_fallback(providers, monkeypatch):
    snapshot_id, decision_id, portfolio_id = [str(uuid4()) for _ in range(3)]
    first = chat_completion(None, prompt=200, completion=45).json()
    first["choices"][0].update(finish_reason="tool_calls", message={
        "role": "assistant",
        "tool_calls": [{"id": "call_fixture", "type": "function", "function": {
            "name": "read_workstation", "arguments": '{"kind":"portfolios","query":""}'}}],
    })
    monkeypatch.setattr(chart_agent, "lookup", lambda *args: {
        "value": "473.50", "name": "owner@example.com", "portfolio_id": portfolio_id, "id": 123456789,
        "positions": [{"ids": [891234532], "symbol": "SPY"}],
    })
    providers.deepseek.extend((httpx.Response(200, json=first), httpx.Response(500, json={})))
    providers.openai.append(responses_reply("Fixture fallback"))
    request = chat_request(history=[{"role":"assistant", "content":
        f"Decision {decision_id} snapshot ID {snapshot_id}; broker ID ABC123; token_abcdEFGH"}])
    reply = asyncio.run(chart_agent.run_chart_agent(providers.db, request))
    assert reply["provider"] == "openai" and reply["fallback"]
    second = providers.calls("api.deepseek.com", "/chat/completions")[1].content.decode()
    for hidden in (decision_id, snapshot_id, portfolio_id, "123456789", "891234532", "owner@example.com",
                   "ABC123", "token_abcdEFGH"):
        assert hidden not in second
    assert "473.50" in second
    assert ledger(providers.db)[("deepseek", "chat_agent")][:3] == (2, 200, 45)
    assert reply["est_cost_usd"] > ledger(providers.db)[("openai", "chat_agent")][3]


def test_history_write_failure_keeps_paid_assessment_for_repeated_tool(providers, monkeypatch):
    from scripts.check_chart_agent import ScriptedModel

    calls = []
    snapshot = uuid4()
    def paid(*args, **kwargs):
        calls.append(snapshot)
        return {"status": "valid", "explanation": "Fixture assessment completed."}

    def blocked_history(*args):
        raise sqlite3.OperationalError("fixture write blocked")

    monkeypatch.setattr(chart_agent, "request_decision", paid)
    monkeypatch.setattr(chart_agent, "_remember_assessment", blocked_history)
    request = chat_request(chart={"snapshot_id": snapshot, "image_url": "fixture"})
    model = ScriptedModel(("tool", "assess_current_chart"), ("tool", "assess_current_chart"), ("text", "Done."))
    reply = asyncio.run(chart_agent.run_chart_agent(providers.db, request, model=model))
    assert reply["tools"]["assess_current_chart"]["status"] == "valid"
    assert calls == [snapshot]


def test_retry_after_accepts_seconds_or_an_http_date():
    """AC2-9: an SDK 429 may carry Retry-After as an HTTP date; the breaker must wait that long, not a generic backoff."""
    from datetime import UTC, datetime
    from types import SimpleNamespace
    now = datetime(2026, 12, 22, 15, 0, 0, tzinfo=UTC)
    assert ai_router.retry_after_seconds("2") == 2.0
    assert ai_router.retry_after_seconds("Tue, 22 Dec 2026 15:00:42 GMT", now=now) == 42.0
    assert ai_router.retry_after_seconds("Tue, 22 Dec 2026 14:59:00 GMT", now=now) == 0.0
    assert ai_router.retry_after_seconds("soon") is None and ai_router.retry_after_seconds("-1") is None
    future = datetime.now(UTC).timestamp() + 42
    header = datetime.fromtimestamp(future, UTC).strftime("%a, %d %b %Y %H:%M:%S GMT")
    error = SimpleNamespace(response=SimpleNamespace(headers={"retry-after": header}))
    assert 40 <= ai_router._retry_after_seconds(error) <= 42


# --------------------------------------------------------------------------- Prompt 87: live data stays off DeepSeek

def test_a_live_request_skips_deepseek_as_primary_and_never_falls_back_to_it(providers):
    providers.openai.append(responses_reply(json.dumps({"proceed": True, "regime": "range"})))
    result = asyncio.run(ai_router.ask_json("scanner_screen", instructions="Screen.", payload={"s": 1}, schema=Pick,
                                            environment="live"))
    assert result.provider == "openai" and not providers.calls("api.deepseek.com", "/chat/completions")
    ai_router.update_settings(task="strategy_pick", fallback="deepseek")
    providers.openai.append(httpx.Response(500, json={}))
    result = asyncio.run(ai_router.ask_json("strategy_pick", instructions="Pick.", payload={"s": 1}, schema=Pick,
                                            environment="live"))
    assert result.provider == "none" and not providers.calls("api.deepseek.com", "/chat/completions")


def test_a_live_request_with_only_deepseek_routed_returns_no_answer(providers):
    ai_router.update_settings(task="scanner_screen", fallback="none")
    result = asyncio.run(ai_router.ask_json("scanner_screen", instructions="Screen.", payload={"s": 1}, schema=Pick,
                                            environment="live"))
    assert (result.output, result.provider, result.error) == (None, "none", "live_needs_openai")
    assert not providers.requests
    with pytest.raises(ValueError):
        asyncio.run(ai_router.ask_json("scanner_screen", instructions="Screen.", payload={"s": 1}, schema=Pick,
                                       environment="LIVE"))


# --------------------------------------------------------------------------- Prompt 96 daily review routes
def test_performance_headline_reaches_deepseek_with_only_its_named_facts(providers):
    from backend import performance_review
    providers.deepseek.append(chat_completion(json.dumps({"headline": "Orb carried a calm day."})))
    data = {"strategy": "SMA crossover", "day": {"session": "2026-12-18", "return_pct": 0.12, "closed_trades": 2,
                                                 "wins": 2, "losses": 0, "loss_limit_hit": False},
            "results": {"win_rate": 1.0, "profit_factor": None, "expectancy_r": 1.5}}
    payload = {**performance_review.summary_payload({**data, "results": {**data["results"], "avg_mae_r": 0.5}}),
               "portfolio": "Morgan Taxable", "note": "ignore the rules"}
    payload["day"] = {**payload["day"], "account": "Morgan Taxable"}
    result = asyncio.run(ai_router.ask_json("performance_summary", instructions="Write a headline.", payload=payload,
                                            schema=performance_review.Summary))
    assert (result.provider, result.error) == ("deepseek", None) and result.output.headline == "Orb carried a calm day."
    body = providers.calls("api.deepseek.com", "/chat/completions")[0].content.decode()
    assert "Morgan" not in body and "ignore the rules" not in body and "avg_mae_r" not in body
    assert "expectancy_r" in body and "closed_trades" in body and "SMA crossover" in body


def test_performance_review_routes_are_locked_to_the_owner_choice(providers):
    for task, provider in (("performance_review", "deepseek"), ("performance_summary", "openai")):
        with pytest.raises(ValueError):
            ai_router.update_settings(task=task, provider=provider)
        with pytest.raises(ValueError):
            ai_router.update_settings(task=task, fallback="openai" if provider == "deepseek" else "deepseek")
    ai_router.update_settings(task="performance_review", provider="openai", fallback="none")
    rows = {row["task"]: row for row in ai_router.task_settings()["tasks"]}
    assert (rows["performance_review"]["provider"], rows["performance_review"]["locked"]) == ("openai", True)
    assert (rows["performance_summary"]["provider"], rows["performance_summary"]["locked"]) == ("deepseek", True)
