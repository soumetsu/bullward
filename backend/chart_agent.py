"""Chart analysis tools and explicit user commands for simulated risk settings."""

import asyncio
from dataclasses import dataclass, field
import json
import re
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from agents import Agent, ModelSettings, OpenAIResponsesModel, RunConfig, RunContextWrapper, Runner, function_tool
from agents.exceptions import AgentsException
from agents.run_config import ToolExecutionConfig
from openai import AsyncOpenAI, OpenAIError
from pydantic import BaseModel, Field

from .chart_capture import MAX_DATA_URL, decode_capture
from .assistant_data import PROMPT, lookup
from .decisions import CHOICES, CROSSOVER_CHOICES, EVIDENCE_CHOICES, STRATEGY, VERDICTS, get_snapshot, request_decision
from .paper import transaction
from .risk import POLICIES, risk_level
from .settings import setting


class ChartAttachment(BaseModel, extra="forbid"):
    snapshot_id: UUID
    image_url: Annotated[str, Field(min_length=1, max_length=MAX_DATA_URL)]


class ChatTurn(BaseModel, extra="forbid"):
    role: Literal["user", "assistant"]
    content: Annotated[str, Field(min_length=1, max_length=2400)]


class ChartAgentRequest(BaseModel, extra="forbid"):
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
        connection.execute("""
            CREATE TABLE IF NOT EXISTS chart_chat_assessments (
                id INTEGER PRIMARY KEY, conversation_id TEXT NOT NULL, symbol TEXT NOT NULL,
                mode TEXT NOT NULL, market_source TEXT NOT NULL,
                decision_id TEXT NOT NULL UNIQUE REFERENCES decisions(id)
            )
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS chart_chat_assessment_scope
            ON chart_chat_assessments (conversation_id, symbol, mode, market_source, id)
        """)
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
    return json.dumps(rules)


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
    if "assess_current_chart" not in state.results:
        if state.chart is None:
            result = {"status": "missing_capture", "explanation": "Capture the current chart and try again."}
        else:
            result = await asyncio.to_thread(request_decision, state.database, str(state.chart.snapshot_id),
                                             image_url=state.chart.image_url)
            state.previous = await asyncio.to_thread(_remember_assessment, state.database, state.conversation_id, result)
        state.results["assess_current_chart"] = result
    result = state.results["assess_current_chart"]
    summary = _assessment_summary(result)
    if compare_with_previous:
        state.comparison_requested = True
        summary["previous_assessment"] = state.previous
    return json.dumps(summary)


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
    return json.dumps(result)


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


async def run_chart_agent(database: Path, request: ChartAgentRequest, *, model=None) -> dict:
    command = await asyncio.to_thread(risk_command, database, request)
    if command is not None:
        return command
    context = ChartAgentContext(database, request.chart, request.conversation_id,
                                profile=str(request.profile_id or ""),book=str(request.book or ""))

    async def run(resolved_model):
        config = RunConfig(tracing_disabled=True, tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1))
        messages = [turn.model_dump() for turn in request.history]
        content = [{"type":"input_text","text":request.question}]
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
        result = await Runner.run(chart_agent.clone(model=resolved_model), messages, context=context,
                                  max_turns=6, run_config=config)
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
        return {"answer": answer, "tools": context.results, "comparison": comparison, "error": None}

    try:
        if model is not None:
            return await run(model)
        key = setting("OPENAI_API_KEY", "OPEN_API_KEY")
        if not key:
            return {"answer": None, "tools": context.results, "error": "The chart agent needs a backend OpenAI key."}
        async with AsyncOpenAI(api_key=key, timeout=20, max_retries=0) as client:
            return await run(OpenAIResponsesModel(model="gpt-4.1-mini", openai_client=client))
    except (OpenAIError, AgentsException):
        return {"answer": None, "tools": context.results, "error": "The chart agent could not finish its response."}
