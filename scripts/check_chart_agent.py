"""Check the SDK tool loop and chart-agent API with controlled model replies."""

import asyncio
from contextlib import closing
from functools import partial
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx2
from agents import Model
from agents.items import ModelResponse
from agents.usage import Usage
from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText

from backend import chart_agent, main
from backend.decisions import STRATEGY, ProviderFailure, SnapshotRequest, create_snapshot, get_decision, request_decision
from backend.observations import initialize_database
from scripts.check_decisions import fixture_png, setup_review_market


class ScriptedModel(Model):
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.outputs = []

    async def get_response(self, system_instructions, input, model_settings, tools, output_schema,
                           handoffs, tracing, **kwargs):
        assert tracing.is_disabled() and model_settings.store is False
        assert not handoffs and [tool.name for tool in tools] == ["read_decision_rules", "assess_current_chart", "read_workstation"]
        assert not tools[0].params_json_schema["properties"]
        assert set(tools[1].params_json_schema["properties"]) == {"compare_with_previous"}
        assert all(tool.params_json_schema["additionalProperties"] is False for tool in tools)
        assert "without running a chart assessment" in tools[0].description
        assert "explicitly" in tools[1].description and "unclear" in system_instructions.lower()
        if isinstance(input, list):
            self.outputs.extend(item["output"] for item in input if item.get("type") == "function_call_output")
        kind, value = next(self.replies)
        if kind in ("tool", "compare"):
            arguments = (json.dumps({"compare_with_previous": kind == "compare"})
                         if value == "assess_current_chart" else "{}")
            item = ResponseFunctionToolCall(type="function_call", call_id=str(uuid4()), name=value, arguments=arguments)
        else:
            item = ResponseOutputMessage(type="message", role="assistant", status="completed", id=str(uuid4()),
                                         content=[ResponseOutputText(type="output_text", text=value, annotations=[])])
        return ModelResponse(output=[item], usage=Usage(), response_id=None)

    def stream_response(self, *args, **kwargs):
        raise AssertionError("Unexpected streaming call")


async def check(database):
    initialize_database(database)
    selection = SnapshotRequest(**setup_review_market(database, "15", 1))
    snapshot = create_snapshot(database, selection, "Controlled fixture")
    attachment = {"snapshot_id": snapshot["id"], "image_url": fixture_png(snapshot["id"])}
    calls = []

    def provider(snapshot, questions, image, context=None):
        assert image == attachment["image_url"]
        calls.append([question["name"] for question in questions])
        if len(calls) > 2:
            raise ProviderFailure("provider_error", "Controlled provider failure.")
        answers = {"verdict": "accept"} if context else {"action": "buy", "crossover": "up", "evidence": "sufficient"}
        return {"id": "controlled", "answers": [{"name": name, "type": "choice", "choice": choice}
                                                  for name, choice in answers.items()]}

    def ledger():
        with closing(sqlite3.connect(database)) as db:
            return [db.execute(f"SELECT * FROM {table}").fetchall()
                    for table in ("paper_accounts", "paper_orders", "paper_fills")]

    before = ledger()
    conversation = str(uuid4())
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=main.app), base_url="http://localhost") as client:
        async def ask(question, model, chart=None, chat_id=conversation):
            with patch.object(main, "run_chart_agent", partial(chart_agent.run_chart_agent, model=model)):
                response = await client.post("/api/chart-agent", json={
                    "question": question, "chart": chart, "conversation_id": chat_id,
                })
            assert response.status_code == 200, response.text
            assert response.headers["Cache-Control"] == "no-store"
            return response.json()

        with (patch.dict(main.app.state._state, {"feed": SimpleNamespace(db_path=database)}),
              patch.object(chart_agent, "request_decision", partial(request_decision, ask=provider))):
            rules = await ask("What does WAIT mean?", ScriptedModel(("tool", "read_decision_rules"), ("text", "Stay flat.")), attachment)
            assert rules["tools"]["read_decision_rules"]["strategy"] == STRATEGY and not calls
            unclear = await ask("Should I wait?", ScriptedModel(("text", "Rule explanation or fresh assessment?")), attachment)
            assert unclear["tools"] == {} and not calls
            invalid = await client.post("/api/chart-agent", json={"question": "Assess this chart", "chart": {"snapshot_id": snapshot["id"]}})
            assert invalid.status_code == 422
            forbidden = await client.post("/api/chart-agent", json={"question": "What is WAIT?"}, headers={"Origin": "https://example.org"})
            assert forbidden.status_code == 403

            async def assessment(chart, *, twice=False):
                tool = ("tool", "assess_current_chart")
                replies = [tool, tool] if twice else [tool]
                model = ScriptedModel(*replies, ("text", "Here is the assessment result."))
                body = await ask("Assess this chart.", model, chart)
                assert body["error"] is None, body
                result = body["tools"]["assess_current_chart"]
                assert json.loads(model.outputs[-1])["status"] == result["status"]
                return result

            assert (await assessment(None))["status"] == "missing_capture"
            mismatch = await assessment({**attachment, "image_url": fixture_png(str(uuid4()))})
            assert mismatch["status"] == "capture_mismatch" and not calls
            result = await assessment(attachment, twice=True)
            assert result["status"] == "valid" and result["proposal"] == "buy", result
            assert len(calls) == 2 and get_decision(database, result["id"]) == result
            failed = await assessment(attachment)
            assert failed["status"] == "provider_error" and "Controlled provider failure" in failed["explanation"]
            assert len(calls) == 3 and ledger() == before

            model = ScriptedModel(("compare", "assess_current_chart"), ("text", "Results compared."))
            body = await ask("Assess this chart again and compare it.", model, attachment)
            assert body["comparison"]["previous"]["id"] == result["id"]
            assert json.loads(model.outputs[-1])["previous_assessment"]["id"] == result["id"]
            current = body["tools"]["assess_current_chart"]
            assert current["status"] == "provider_error"
            for different_scope in (
                {**snapshot, "replay": None},
                {**snapshot, "facts": {**snapshot["facts"], "symbol": "MSFT"}},
                {**snapshot, "facts": {**snapshot["facts"], "market_source": "Other recording source"}},
            ):
                with patch.object(chart_agent, "get_snapshot", return_value=different_scope):
                    assert chart_agent._remember_assessment(database, conversation, current) is None
            assert chart_agent._remember_assessment(database, str(uuid4()), current) is None
            assert ledger() == before
    print("PASS: SDK tool schemas, rules, clarification, capture validation, repeat calls, scoped history, failures, and unchanged ledger.")


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        asyncio.run(check(Path(folder) / "agent.sqlite3"))
