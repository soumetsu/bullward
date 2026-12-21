"""Chart analysis tools and explicit user commands for simulated risk settings.

Typed chat is the ai_router task "chat_agent": DeepSeek (text only, Agents SDK chat-completions model) by default,
with the earlier OpenAI path (gpt-4.1-mini with the chart image) as fallback. assess_current_chart still runs the
OpenAI trading decision (request_decision) unchanged. No tool writes orders or settings.
"""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
import json
import re
import time
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from agents import (Agent, ModelSettings, OpenAIChatCompletionsModel, OpenAIResponsesModel, RunConfig,
                    RunContextWrapper, Runner, function_tool)
from agents.exceptions import AgentsException
from agents.run_config import ToolExecutionConfig
from openai import OpenAIError
from pydantic import BaseModel, Field

from . import ai_router

from .chart_capture import MAX_DATA_URL, decode_capture
from .assistant_data import PROMPT, lookup
from .decisions import CHOICES, CROSSOVER_CHOICES, EVIDENCE_CHOICES, STRATEGY, VERDICTS, get_snapshot, request_decision
from .paper import transaction
from .risk import POLICIES, risk_level


class ChartAttachment(BaseModel, extra="forbid"):
    snapshot_id: UUID
    image_url: Annotated[str, Field(min_length=1, max_length=MAX_DATA_URL)]


class ChatTurn(BaseModel, extra="forbid"):
    role: Literal["user", "assistant"]
    content: Annotated[str, Field(min_length=1, max_length=2400)]


class ChartAgentRequest(BaseModel, extra="forbid"):
    request_id: UUID | None = None
    profile_id: UUID | None = None
    book: UUID | Literal["live"] | None = None
    ticker: str = ""
    question: Annotated[str, Field(min_length=1, max_length=1200, pattern=r"\S")]
    chart: ChartAttachment | None = None
    conversation_id: UUID | None = None
    history: Annotated[list[ChatTurn], Field(max_length=12)] = Field(default_factory=list)


@dataclass
class ChartAgentContext:
    database: Path
    chart: ChartAttachment | None = None
    conversation_id: UUID | None = None
    results: dict = field(default_factory=dict)
    previous: dict | None = None
    comparison_requested: bool = False
    profile: str = ""
    book: str = ""
    provider: str = ai_router.OPENAI
    assessment_task: asyncio.Task | None = None


def _tool_output(context: "ChartAgentContext", value, *, kind) -> str:
    if context.provider == ai_router.DEEPSEEK and kind != "rules":
        fields = {
            "assessment": ("status", "proposal", "probability", "symbol", "interval", "decision_time"),
            "chart": ("symbol", "interval", "close", "decision_time", "previous_close"),
            "market": ("symbol", "price", "trade_time", "session_for_bars"),
            "portfolios": ("cash", "value", "gain_loss", "day_change", "risk_level"),
        }.get(kind, ())
        data = value.get("facts", value)
        clean = {key: data[key] for key in fields if isinstance(data.get(key), (str, int, float, bool))}
        bars = value.get("candles", value.get("bars"))
        if kind in ("market", "chart") and isinstance(bars, list):
            clean["bars"] = [{key: row[key] for key in ("open", "high", "low", "close", "volume")
                              if isinstance(row.get(key), (int, float))}
                             for row in bars[-60:] if isinstance(row, dict)]
        if kind == "assessment" and isinstance(value.get("previous_assessment"), dict):
            clean["previous_assessment"] = {key: value["previous_assessment"][key] for key in fields
                                             if key in value["previous_assessment"]}
        if not clean:
            clean = {"status": "No shareable data available."}
        value = clean
    return json.dumps(ai_router.scrub(value))


def _assessment_summary(result):
    summary = {key: result[key] for key in ("id", "snapshot_id", "status", "proposal", "probability", "explanation")
               if key in result}
    if facts := result.get("facts"):
        summary.update({key: facts[key] for key in ("symbol", "interval", "decision_time")})
    return summary


def _remember_assessment(database, conversation_id, result):
    if not conversation_id or not result.get("capture"):
        return None
    snapshot = get_snapshot(database, result["snapshot_id"])
    facts = snapshot["facts"]
    mode = "replay" if snapshot["replay"] is not None else "live"
    scope = (str(conversation_id), facts["symbol"], mode, facts["market_source"])
    with transaction(database) as connection:
        previous = connection.execute("""
            SELECT d.decision_json FROM chart_chat_assessments a JOIN decisions d ON a.decision_id = d.id
            WHERE a.conversation_id = ? AND a.symbol = ? AND a.mode = ? AND a.market_source = ?
            ORDER BY a.id DESC LIMIT 1
        """, scope).fetchone()
        if result["analyst"]["status"] == result["reviewer"]["status"] == "valid":
            connection.execute("""
                INSERT INTO chart_chat_assessments (conversation_id, symbol, mode, market_source, decision_id)
                VALUES (?, ?, ?, ?, ?)
            """, (*scope, result["id"]))
    return _assessment_summary(json.loads(previous[0])) if previous else None


def _describe_assessment(label, summary):
    chart_time = summary["decision_time"][:16].replace("T", " ")
    choice = summary.get("proposal") or "choice unavailable"
    probability = summary.get("probability")
    probability_text = "probability unavailable" if probability is None else f"{probability:.1%} returned probability"
    return f"{label} {summary['symbol']} at {chart_time} UTC: {choice} ({probability_text})."


def _compare_assessments(previous, current):
    if not previous:
        return "There is no earlier assessment for this ticker and data mode in this chat."
    before, after = previous.get("proposal"), current.get("proposal")
    if not before or not after:
        return "Both assessments need a returned choice to compare them."
    change = f"The choice stayed at {after}." if before == after else f"The choice changed from {before} to {after}."
    earlier, latest = previous.get("probability"), current.get("probability")
    if earlier is not None and latest is not None:
        points = round((latest - earlier) * 100, 1)
        if points:
            direction = "rose" if points > 0 else "fell"
            change += f" The returned probability {direction} by {abs(points):.1f} percentage points."
        else:
            change += " The returned probability stayed the same."
    return change


@function_tool(description_override=(
    "Use when the user asks what a decision label means, how the strategy works, or what conditions "
    "trigger an outcome. Retrieve the app's current rules so you can explain them without running a chart assessment."
))
def read_decision_rules(context: RunContextWrapper[ChartAgentContext]) -> str:
    rules = {"strategy": STRATEGY, "actions": CHOICES, "crossovers": CROSSOVER_CHOICES,
             "evidence": EVIDENCE_CHOICES, "review_verdicts": VERDICTS}
    context.context.results["read_decision_rules"] = rules
    return _tool_output(context.context, rules, kind="rules")


@function_tool(description_override=(
    "Use only when the user explicitly asks to assess or reassess the chart they are viewing. "
    "Request a new decision through Ask about chart using the snapshot attached to this request. "
    "Set compare_with_previous to true when the user asks to compare with an earlier assessment in this chat. "
    "If ambiguous, ask whether the user wants a rule explanation or a fresh assessment."
))
async def assess_current_chart(context: RunContextWrapper[ChartAgentContext], compare_with_previous: bool = False) -> str:
    """Assess the supplied chart.

    Args:
        compare_with_previous: Include the previous assessment for the same ticker and data mode in this chat.
    """
    state = context.context
    async def assess():
        if state.chart is None:
            result = {"status": "missing_capture", "explanation": "Capture the current chart and try again."}
        else:
            result = await asyncio.to_thread(request_decision, state.database, str(state.chart.snapshot_id),
                                             image_url=state.chart.image_url)
        state.results["assess_current_chart"] = result
        if state.chart is not None:
            try:
                state.previous = await asyncio.to_thread(_remember_assessment, state.database,
                                                         state.conversation_id, result)
            except Exception:
                # The completed, paid result remains available when only conversation history failed.
                pass

    if state.assessment_task is None:
        state.assessment_task = asyncio.create_task(assess())
    await asyncio.shield(state.assessment_task)
    result = state.results["assess_current_chart"]
    summary = _assessment_summary(result)
    if compare_with_previous:
        state.comparison_requested = True
        summary["previous_assessment"] = state.previous
    return _tool_output(state, summary, kind="assessment")


@function_tool
async def read_workstation(context: RunContextWrapper[ChartAgentContext],
                           kind: Literal["portfolios","market","search","chart"], query: str = "") -> str:
    """Read fresh data. Query is empty for selected portfolio or chart, exact portfolio name for another,
    ticker for market, or company name for search."""
    state = context.context
    try:
        chart = None
        if kind == "chart" and state.chart:
            snapshot = await asyncio.to_thread(get_snapshot,state.database,str(state.chart.snapshot_id))
            if snapshot:
                chart = {"facts":snapshot["facts"],"candles":snapshot["candles"][-60:]}
        result = await asyncio.to_thread(lookup,state.database,state.profile,state.book,kind,query,chart)
    except Exception:
        result = {"error":"Workstation lookup failed. Try again."}
    state.results.setdefault("read_workstation",[]).append(result)
    if not isinstance(result, dict):
        return _tool_output(state, {"status": "Search completed."}, kind=kind)
    return _tool_output(state, result, kind=kind)


chart_agent = Agent[ChartAgentContext](
    name="Bullward chart assistant",
    instructions=PROMPT + "\n" + (
        "Explain the workstation's simulated chart decisions. For a rule question call read_decision_rules only. "
        "For an explicit request to assess or reassess the current chart call assess_current_chart once. "
        "If unclear, for example 'Should I wait?', ask whether they want the meaning of WAIT or an assessment "
        "of the current chart. Offer these as choices and call no tools. Proceed directly when the intent is clear. "
        "For a new decision and comparison, call assess_current_chart with compare_with_previous=true. Use only its "
        "earlier assessment, compare both UTC chart times, and say if none is available. Treat chat history as "
        "conversation context and never as assessment evidence. "
        "The user can change paper risk in Paper Trade automation or by sending /risk conservative, /risk balanced or /risk aggressive "
        "with a live chart selected. /risk reads the setting. Never claim to change settings or execute trades. "
        "Report the actual tool result and any error. Never invent a chart result or give investment advice."
    ),
    tools=[read_decision_rules, assess_current_chart, read_workstation],
    model_settings=ModelSettings(parallel_tool_calls=False, store=False, max_tokens=450),
)


def risk_command(database, request):
    # Only the current, complete user message can write. Never parse history or model output.
    message = " ".join(request.question.lower().split()).rstrip(".")
    match = re.fullmatch(r"(?:/risk|set (?:paper |automation )?risk(?: to)?)(?: (conservative|balanced|aggressive))?", message)
    if not match:
        if message.startswith(("/risk", "set risk", "set paper risk", "set automation risk")):
            return {"error": "Use /risk, /risk conservative, /risk balanced or /risk aggressive."}
        return None
    snapshot = get_snapshot(database, str(request.chart.snapshot_id)) if request.chart else None
    account = (snapshot or {}).get("facts", {}).get("account")
    if not account or snapshot.get("replay"):
        return {"error": "Select a completed live chart candle and paper portfolio before using /risk."}
    book = account["book"]
    with transaction(database) as connection:
        row = connection.execute("SELECT name FROM paper_portfolios WHERE id=?", (book,)).fetchone()
        if not row:
            return {"error": "The selected paper portfolio is unavailable."}
        level = risk_level(connection, book, match[1])
    answer = (f"{row[0]} uses {level} risk for future OpenAI paper decisions. {POLICIES[level]} "
              "Crossover, review and balance checks still apply. Existing orders and SMA-only runs are unchanged.")
    return {"answer": answer, "tools": {"paper_risk": {"portfolio": row[0], "level": level}},
            "comparison": None, "error": None}


DEEPSEEK_NOTE = (
    "\nThis chat model is text only: no chart image is attached. When the user asks about the chart they are "
    "viewing, call read_workstation with kind='chart' to read the frozen chart's facts and recent candles as data. "
    "assess_current_chart still runs the workstation's separate image-based decision."
)
CHAT_ERRORS = {
    "daily_cap": "The daily AI spend cap is reached. Raise it in Profile settings › AI providers or try again "
                 "after 00:00 UTC.",
    "unconfigured": "The chart agent needs a backend DeepSeek or OpenAI key.",
}
# Secret-free wording for one provider's failure kind (ai_router.classify kinds and _available reasons).
FAILURE_TEXT = {
    "balance": "has no credit balance",
    "auth": "rejected the API key",
    "unconfigured": "has no API key configured",
    "rate_limit": "is rate-limiting requests",
    "server": "returned a server error",
    "timeout": "timed out",
    "network": "could not be reached",
    "bad_request": "rejected the request",
    "invalid_output": "returned an unusable answer",
    "agent_error": "could not finish the tool run",
    "unexpected": "failed unexpectedly",
}


def describe_failure(provider: str, kind: str | None) -> str:
    """'DeepSeek has no credit balance' from ('deepseek', 'balance'); breaker-open reasons use the trip kind."""
    kind = (kind or "unexpected").removeprefix("breaker_open:")
    label = ai_router.LABELS.get(provider, provider)
    return f"{label} {FAILURE_TEXT.get(kind, 'failed')}"


def describe_route_error(error: str | None) -> str:
    """User-facing text for AIResult.error: a fixed message for the cap or no keys, else each route's reason."""
    if error in CHAT_ERRORS:
        return CHAT_ERRORS[error]
    parts = []
    for item in (error or "").split("; "):
        provider, _, kind = item.partition(":")
        if provider in ai_router.LABELS and kind:
            parts.append(describe_failure(provider, kind))
    if not parts:
        return "The chart agent could not finish its response."
    return "The chart agent could not answer: " + "; ".join(parts) + "."


def _deepseek_agent(model, max_tokens):
    # No store and no parallel_tool_calls: DeepSeek rejects or ignores OpenAI-only parameters. Tools stay serial
    # through ToolExecutionConfig(max_function_tool_concurrency=1).
    return chart_agent.clone(model=model, instructions=chart_agent.instructions + DEEPSEEK_NOTE,
                             model_settings=ModelSettings(max_tokens=max_tokens,
                                                          extra_body={"thinking": {"type": "disabled"}}))


_requests = OrderedDict()
_REQUEST_TTL = 15 * 60
_REQUEST_LIMIT = 128


async def run_chart_agent(database: Path, request: ChartAgentRequest, *, model=None) -> dict:
    if request.request_id is None or model is not None:
        return await _run_chart_agent(database, request, model=model)
    key = (database, request.profile_id, request.book, request.conversation_id, request.request_id)
    now = time.monotonic()
    for old, (stamp, _, task) in list(_requests.items()):
        if task.done() and now - stamp > _REQUEST_TTL:
            _requests.pop(old)
    cached = _requests.get(key)
    if cached:
        _, original, task = cached
        if original != request.question:
            return {"error": "This chat request ID belongs to a different question."}
        return await asyncio.shield(task)
    if len(_requests) >= _REQUEST_LIMIT:
        return {"error": "Too many recent chat requests. Try again shortly."}
    task = asyncio.create_task(_run_chart_agent(database, request))
    _requests[key] = (now, request.question, task)
    return await asyncio.shield(task)


async def _run_chart_agent(database: Path, request: ChartAgentRequest, *, model=None) -> dict:
    command = await asyncio.to_thread(risk_command, database, request)
    if command is not None:
        return command
    context = ChartAgentContext(database, request.chart, request.conversation_id,
                                profile=str(request.profile_id or ""),book=str(request.book or ""))

    async def run(agent, *, text_only):
        config = RunConfig(tracing_disabled=True, tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1))
        messages = [dict(role=turn.role, content=ai_router.scrub_text(turn.content)) for turn in request.history]
        if text_only:
            # DeepSeek: one plain-text user message, never an image part; scrubbed like every routed payload.
            text = request.question + (("\nSelected chart ticker: " + request.ticker) if request.ticker else "")
            if request.chart:
                text += "\nA chart is open; read it with read_workstation(kind='chart')."
            messages = [dict(turn, content=ai_router.scrub_text(turn["content"])) for turn in messages]
            messages.append({"role": "user", "content": ai_router.scrub_text(text)})
        else:
            content = [{"type":"input_text","text":ai_router.scrub_text(request.question)}]
            if request.ticker:
                content.append({"type":"input_text","text":"Selected chart ticker: "+request.ticker})
            if request.chart:
                try:
                    _, tag = decode_capture(request.chart.image_url)
                    if tag == str(request.chart.snapshot_id):
                        content.append({"type":"input_image","image_url":request.chart.image_url,"detail":"auto"})
                except ValueError:
                    pass
            messages.append({"role": "user", "content": content})
        result = await Runner.run(agent, messages, context=context, max_turns=6, run_config=config)
        assessment = context.results.get("assess_current_chart")
        answer = result.final_output if assessment is None else assessment["explanation"]
        comparison = None
        if assessment is not None and context.comparison_requested and assessment.get("facts"):
            current = _assessment_summary(assessment)
            lines = [f"{answer}\n"]
            if context.previous:
                lines.append(_describe_assessment("Earlier", context.previous))
            lines.extend((_describe_assessment("Current", current), _compare_assessments(context.previous, current)))
            answer = "\n".join(lines)
            comparison = {"previous": context.previous, "current": current}
        reply = {"answer": answer, "tools": context.results, "comparison": comparison, "error": None}
        usage = result.context_wrapper.usage
        return reply, ai_router.Usage(int(usage.input_tokens or 0), int(usage.output_tokens or 0))

    if model is not None:
        # Injected model (scripts and fixtures): the earlier OpenAI-shaped path, outside the router and ledger.
        try:
            reply, _ = await run(chart_agent.clone(model=model), text_only=False)
            return dict(reply, provider=ai_router.OPENAI, model=getattr(model, "model", None), fallback=False)
        except (OpenAIError, AgentsException):
            return {"answer": None, "tools": context.results, "error": "The chart agent could not finish its response.",
                    "provider": ai_router.NONE, "model": None, "fallback": False}

    max_tokens = ai_router.TASKS["chat_agent"].max_tokens
    failures = {}
    meter = ai_router.ChatMeter()

    async def attempt(provider, model_name, timeout):
        context.provider = provider
        # A finished chart assessment is kept (it must not run twice); lookups from a failed attempt are dropped.
        context.results = {key: value for key, value in context.results.items() if key == "assess_current_chart"}
        try:
            async with ai_router.client(provider, timeout, meter=meter) as api:
                if provider == ai_router.DEEPSEEK:
                    agent = _deepseek_agent(OpenAIChatCompletionsModel(model=model_name, openai_client=api),
                                            max_tokens)
                    return await run(agent, text_only=True)
                return await run(chart_agent.clone(model=OpenAIResponsesModel(model=model_name, openai_client=api)),
                                 text_only=False)
        except Exception as error:
            failures[provider] = ai_router.classify(error).kind
            raise

    routed = await ai_router.route("chat_agent", attempt, meter=meter)
    if routed.output is None:
        # A paid chart tool runs in a thread and can outlive the chat attempt deadline.
        # Keep the request attached until its assessment can be returned to a retry.
        if context.assessment_task is not None:
            try:
                await asyncio.shield(context.assessment_task)
            except Exception:
                pass
            if assessment := context.results.get("assess_current_chart"):
                return {"answer": assessment["explanation"], "tools": context.results, "comparison": None,
                        "error": None, "provider": ai_router.OPENAI, "model": None, "fallback": False,
                        "fallback_reason": None, "est_cost_usd": routed.est_cost_usd}
        return {"answer": None, "tools": context.results, "comparison": None,
                "error": describe_route_error(routed.error), "provider": ai_router.NONE, "model": None,
                "fallback": False, "fallback_reason": None, "est_cost_usd": routed.est_cost_usd}
    reason = None
    if routed.fallback:
        # The primary is the other provider: it either failed in this request or was skipped (no key, breaker open).
        primary = ai_router.DEEPSEEK if routed.provider == ai_router.OPENAI else ai_router.OPENAI
        kind = failures.get(primary)
        if kind is None:
            kind = ai_router.breaker_state(primary)["reason"] if ai_router.configured(primary) else "unconfigured"
        reason = describe_failure(primary, kind)
    return dict(routed.output, provider=routed.provider, model=routed.model, fallback=routed.fallback,
                fallback_reason=reason, est_cost_usd=round(routed.est_cost_usd, 6))
