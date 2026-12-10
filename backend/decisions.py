"""Freeze completed-candle evidence and record model proposals for paper accounts."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
from hashlib import sha256
import json
import os
import sqlite3
from typing import Annotated, Literal
from urllib.error import HTTPError, URLError
from http.client import HTTPException as TransportError
from urllib.request import Request, urlopen
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, Field

from .candles import load_observed_minutes
from .chart_capture import MAX_DATA_URL, decode_capture
from .settings import setting
from .indicators import IndicatorRequest, calculate_indicators, configurations
from .live_feed import SYMBOL
from .market_bars import Session, candle_session, merge_minutes
from .timeframes import trading_bounds
from .observations import SOURCE, SOURCE_LABELS
from .paper import DEFAULT_ORDER_SIZE, LIVE_BOOK, STARTING_CASH, _has_accounts, is_live_book, stamp, transaction
from .timeframes import EASTERN, INTERVAL_MINUTES, aggregate_candles, session_bounds

MAX_ROW = 2**63 - 1
RowId = Annotated[int, Field(strict=True, ge=1, le=MAX_ROW)]
Window = Annotated[int, Field(strict=True, gt=0)]
Interval = Literal["1m", "5m", "15m", "1h", "1d"]
MODEL = "gpt-6-luna"
QUESTION_NAME = "paper_action"
CHOICES = {
    "buy": "Add the configured order size in shares if simulated cash covers it.",
    "sell": "Reduce the existing position by the configured order size.",
    "hold": "Keep the existing open position.",
    "wait": "Stay flat in the paper account.",
    "close": "Exit the entire existing position.",
}
CROSSOVER_CHOICES = {
    "up": "The short SMA visibly crosses above the long SMA at the selected candle.",
    "down": "The short SMA visibly crosses below the long SMA at the selected candle.",
    "none": "No crossover is visible at the selected candle.",
    "unreadable": "The crossover cannot be read from the chart.",
}
EVIDENCE_CHOICES = {
    "sufficient": "The chart visibly supports an assessment at the cutoff.",
    "insufficient": "The chart lacks enough readable information at the cutoff.",
}
VERDICTS = {
    "accept": "The proposal is supported by the frozen evidence and all paper rules.",
    "reject_insufficient_cash": "The paper account cannot afford the proposed buy.",
    "reject_unsupported_signal": "The signal, visual evidence, or position does not support the proposal.",
}
STRATEGY = (
    "Buy requires an upward SMA crossover. Sell and close require a downward SMA crossover. "
    "Hold keeps an open position, and wait requires a flat position. "
    "Use the configured size for buy and sell and the whole position for close."
)


class ReplayContext(BaseModel):
    start: AwareDatetime
    cursor: RowId
    through_id: RowId
    book: UUID | None = None


class SnapshotRequest(BaseModel):
    chart_session: Session | None = None
    symbol: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^\S+$")] = SYMBOL
    interval: Interval = "1m"
    timestamp: AwareDatetime
    range_start: AwareDatetime | None = None
    short: Window = 2
    long: Window = 3
    book: UUID | Literal["live"] = LIVE_BOOK
    replay: ReplayContext | None = None


class DecisionRequest(BaseModel):
    snapshot_id: UUID | None = None
    image_url: Annotated[str | None, Field(max_length=MAX_DATA_URL)] = None


class ProviderFailure(Exception):
    def __init__(self, status, detail, issue=None):
        super().__init__(detail)
        self.status = status
        self.issue = issue


def _candle_end(start, interval):
    session = session_bounds(start.astimezone(EASTERN).date())
    duration = timedelta(minutes=INTERVAL_MINUTES[interval])
    if session and session[0] <= start < session[1] and (start - session[0]) % duration == timedelta():
        return min(start + duration, session[1])
    raise ValueError("Select a regular-session candle start aligned to the requested interval.")


def _order_size(variable, fallback):
    try:
        size = int(os.environ.get(variable, str(fallback)))
    except ValueError:
        size = 0
    if not 1 <= size <= 2**53 - 1:
        raise ValueError(f"{variable} must be a positive whole number of shares.")
    return size


def _historical_account(connection, symbol, book, cutoff, through_id, at_id):
    live = book is not None and is_live_book(connection, book)
    if _has_accounts(connection) and book:
        account = connection.execute("SELECT symbol FROM paper_accounts WHERE id = ?", (book,)).fetchone()
        if not live and account and account[0] != symbol:
            return None
        fill = connection.execute(
            """SELECT p.cash, p.shares
               FROM paper_fills f JOIN paper_orders o ON o.id = f.order_id
               LEFT JOIN paper_pnl p ON p.account_id = o.account_id
                  AND p.event = 'Fill' AND p.event_key = CAST(o.id AS TEXT)
               WHERE o.account_id = ? AND o.symbol = ? AND f.executed_at <= ?
                 AND (? OR (f.observation_id <= ? AND
                      (f.executed_at < ? OR f.observation_id <= ?)))
               ORDER BY f.executed_at DESC, f.order_id DESC LIMIT 1""",
            (book, symbol, cutoff, live, through_id, cutoff, at_id),
        ).fetchone()
        if live and account:
            # Cash is shared across tickers. Shares above belong only to the requested ticker.
            latest = connection.execute("""
                SELECT p.cash, f.executed_at FROM paper_fills f JOIN paper_orders o ON o.id=f.order_id
                JOIN paper_pnl p ON p.account_id=o.account_id AND p.event='Fill' AND p.event_key=CAST(o.id AS TEXT)
                WHERE o.account_id=? AND f.executed_at<=? ORDER BY f.executed_at DESC, o.id DESC LIMIT 1
            """, (book, cutoff)).fetchone()
            cash = latest[0] if latest else STARTING_CASH
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name='portfolio_contributions'").fetchone():
                if not latest:
                    initial = connection.execute("SELECT starting_cash FROM paper_portfolios WHERE id=?", (book,)).fetchone()
                    if initial:
                        cash = initial[0]
                for amount, in connection.execute(
                    "SELECT amount FROM portfolio_contributions WHERE portfolio_id=? AND added_at>? AND added_at<=?",
                    (book, latest[1] if latest else "", cutoff),
                ):
                    cash = str(Decimal(cash) + Decimal(amount))
            shares = fill[1] if fill else 0
            if not fill and connection.execute("SELECT 1 FROM sqlite_master WHERE name='opening_positions'").fetchone():
                initial = connection.execute("SELECT shares FROM opening_positions WHERE book=? AND symbol=? AND imported<=?",
                                             (book, symbol, cutoff)).fetchone()
                if initial:
                    shares = initial[0]
            return {"book": book, "cash": cash, "shares": shares}
        if fill:
            return {"book": book, "cash": fill[0], "shares": fill[1]} if fill[0] is not None else None
        if not account and book != LIVE_BOOK:
            return None
    elif book and book != LIVE_BOOK:
        return None
    return {"book": book, "cash": STARTING_CASH, "shares": 0}


def _replay_cutoff(connection, replay, symbol, cutoff):
    if replay is None:
        return None, MAX_ROW, MAX_ROW, LIVE_BOOK, SOURCE
    start = replay.start.astimezone(UTC)
    row = connection.execute(
        """SELECT received_at_utc, source FROM observations
           WHERE id = ? AND id <= ? AND ticker = ? AND received_at_utc >= ?""",
        (replay.cursor, replay.through_id, symbol, stamp(start)),
    ).fetchone()
    if not row or start >= cutoff or row[0] < stamp(cutoff):
        raise ValueError("Replay must reach the candle close before its decision can be frozen.")
    at_id = replay.cursor if row[0] == stamp(cutoff) else MAX_ROW
    return start, replay.through_id, at_id, str(replay.book) if replay.book else None, row[1]


def _read_evidence(db_path, request, cutoff, symbol):
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection, connection:
        connection.execute("BEGIN")
        received_from, through_id, at_id, book, provider = _replay_cutoff(connection, request.replay, symbol, cutoff)
        if request.replay is None:
            book = str(request.book)
            if not is_live_book(connection, book):
                raise ValueError("Select a paper portfolio for the chart analysis.")
        elif book and is_live_book(connection, book):
            raise ValueError("Replay analysis requires a replay account.")
        minutes, _ = load_observed_minutes(
            db_path, symbol, as_of=cutoff, received_from=received_from,
            through_id=through_id, at_id=at_id, connection=connection, source=provider,
        )
        if request.replay is None:
            # Only manual inspection may use history downloaded after the candle closed.
            known_at = datetime.now(UTC) if request.chart_session else cutoff
            minutes = merge_minutes(connection, symbol, minutes, request.chart_session or "RTH", cutoff, known_at)
        account = _historical_account(connection, symbol, book, stamp(cutoff), through_id, at_id)
        test_data = connection.execute(
            """SELECT 1 FROM observations WHERE source = ? AND ticker = ?
                 AND received_at_utc >= ? AND (received_at_utc, id) <= (?, ?)
                 AND id <= ? AND source_time_ms <= ?
                 AND source_message_json ->> '$.test_data' = 1 LIMIT 1""",
            (provider, symbol, stamp(received_from) if received_from else "", stamp(cutoff),
             at_id, through_id, int(cutoff.timestamp() * 1000)),
        ).fetchone()
    return minutes, account, test_data is not None, provider


def create_snapshot(db_path, request, source, *, risk=None, strategy="sma", automation_account=None, options=False, mixed=False, previous=None):
    start = request.timestamp.astimezone(UTC)
    if request.chart_session:
        if request.replay:
            raise ValueError("Use recorded observations for replay decisions.")
        session = candle_session(start, request.chart_session)
        opened, closed = trading_bounds(start, session)
        duration = timedelta(minutes=INTERVAL_MINUTES[request.interval])
        if (request.interval == "1d" and start != opened) or (start - opened) % duration:
            raise ValueError("Choose the beginning of a chart candle.")
        cutoff = closed if request.interval == "1d" else min(start + duration, closed)
    else:
        cutoff = _candle_end(start, request.interval)
    if cutoff > datetime.now(UTC):
        raise ValueError("The selected candle is still forming.")
    if request.short >= request.long:
        raise ValueError("The short SMA window must be smaller than the long window.")
    if request.range_start and request.range_start > start:
        raise ValueError("The chart range must include the selected candle. Reset the view and recapture.")
    symbol = request.symbol.upper()
    minutes, account, test_data, provider = _read_evidence(db_path, request, cutoff, symbol)
    if request.chart_session and not request.replay and automation_account is None:
        from . import venues, option_strategy
        with closing(sqlite3.connect(db_path)) as reader:
            special=venues.exists(reader,"tickets") and reader.execute(
                "SELECT 1 FROM tickets WHERE book=? UNION SELECT 1 FROM sandbox_book WHERE book=?",
                (str(request.book),str(request.book))).fetchone()
        if special:
            automation_account=option_strategy.account(db_path,str(request.book),symbol)
    if provider != SOURCE:
        source = SOURCE_LABELS[provider]
    ended = [row for row in aggregate_candles(minutes, request.interval, cutoff) if row["ended"]]
    candles = [row["candle"] for row in ended]
    indicator_result = calculate_indicators(IndicatorRequest(
        short=request.short, long=request.long, interval=request.interval,
        candles=[{**row["candle"], "ended": True, "observed_minutes": row["observed_minutes"],
                  "expected_minutes": row["expected_minutes"]} for row in ended],
    ), configurations(db_path))
    timestamp = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    selected = next((candle for candle in candles if candle["timestamp"] == timestamp), None)
    indicator_values = [
        next((point["value"] for point in item["points"] if point["timestamp"] == timestamp), None)
        for item in indicator_result["series"][:2]
    ]
    if automation_account is not None:
        account=automation_account
    crossover = next((item["direction"] for item in indicator_result["crossovers"] if
                      item["timestamp"] == timestamp), None)
    missing = []
    if selected is None or selected["close"] <= 0:
        missing.append("completed candle closing price")
    if strategy == "sma" and None in indicator_values:
        missing.append("both completed-candle SMAs")
    if account is None:
        missing.append("paper account at candle close")
    order_size = _order_size("INVEST_PAPER_ORDER_SIZE", DEFAULT_ORDER_SIZE)
    facts = {
        "symbol": symbol, "interval": request.interval, "candle_timestamp": timestamp,
        "decision_time": stamp(cutoff), "close": selected["close"] if selected else None,
        "sma": {"short": indicator_values[0], "long": indicator_values[1],
                "short_window": request.short, "long_window": request.long, "crossover": crossover},
        "account": account, "order_size": order_size,
        "sell_size": _order_size("INVEST_PAPER_SELL_SIZE", order_size),
        "market_source": source, "market_data": "constructed" if test_data else "recorded",
    }
    if strategy != "sma":
        from .indicators import trading_signal
        closes = [float(c["close"]) for c in candles if c["timestamp"] <= timestamp]
        facts["signal"] = trading_signal(strategy, closes, request.short, request.long)
        if not facts["signal"]["ready"]:
            missing.append(facts["signal"]["explanation"])
    if risk is not None:
        from .risk import apply_policy
        apply_policy(facts, risk)
    if previous:
        from .run_handoff import summarize
        facts["handoff"]=summarize(previous,candles,indicator_result["crossovers"],request.interval)
    if mixed:
        facts["mixed"]=True
    if options:
        from .option_strategy import candidate
        try:
            facts["option_plan"]=candidate(db_path,facts)
        except Exception:
            facts["option_plan"]={"reason":"Option data unavailable. Skip this candle."}
    if request.range_start:
        candles = [candle for candle in candles if datetime.fromisoformat(candle["timestamp"]) >= request.range_start]
    chart_times = {candle["timestamp"] for candle in candles}
    if request.chart_session:
        facts.update(market_data="retrospective", chart_session=request.chart_session,
                     evidence_note="Chart may include bars downloaded after the cutoff. Analysis only.")
    for item in indicator_result["series"]:
        item["points"] = [point for point in item["points"] if point["timestamp"] in chart_times]
    indicator_result["crossovers"] = [
        item for item in indicator_result["crossovers"] if item["timestamp"] in chart_times
    ]
    if candles:
        facts["chart_range"] = {"from": candles[0]["timestamp"], "to": candles[-1]["timestamp"]}
    snapshot = {
        "id": str(uuid4()), "facts": facts, "candles": candles, "indicators": indicator_result,
        "missing": missing, "replay": request.replay.model_dump(mode="json") if request.replay else None,
    }
    with transaction(db_path) as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS decision_snapshots (
                id TEXT PRIMARY KEY, snapshot_json TEXT NOT NULL CHECK (json_valid(snapshot_json))
            )
        """)
        connection.execute("INSERT INTO decision_snapshots VALUES (?, ?)", (snapshot["id"], json.dumps(snapshot)))
    return snapshot


def _load(db_path, table, column, record_id):
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name = ? AND type = 'table'", (table,)).fetchone():
            row = connection.execute(f"SELECT {column} FROM {table} WHERE id = ?", (record_id,)).fetchone()
            return json.loads(row[0]) if row else None
    return None


def get_snapshot(db_path, record_id):
    return _load(db_path, "decision_snapshots", "snapshot_json", record_id)


def get_decision(db_path, record_id):
    return _load(db_path, "decisions", "decision_json", record_id)


def _question(name, instructions, choices):
    return {"type": "choice", "name": name, "instructions": instructions,
            "choices": [{"value": key, "description": meaning} for key, meaning in choices.items()]}


def _analyst_questions(chart):
    questions = [_question("action" if chart else QUESTION_NAME,
                           f"Propose one action for this long-only paper account. {STRATEGY}", CHOICES)]
    if chart:
        questions.extend([
            _question("crossover", "What crossover is visible at the selected candle? Use the image for this answer.",
                      CROSSOVER_CHOICES),
            _question("evidence", "Is the chart image sufficient to assess the signal at the cutoff?", EVIDENCE_CHOICES),
        ])
    return questions


def _openai_429(error):
    try:
        body = json.loads(error.read(16384))
        detail = body.get("error", {}) if isinstance(body, dict) else {}
    except (ValueError, UnicodeError, OSError, AttributeError):
        detail = {}
    detail = detail if isinstance(detail, dict) else {}
    code, kind = detail.get("code"), detail.get("type")
    quota = ("insufficient_quota", "billing_not_active", "credit_balance_exhausted",
             "organization_spend_limit_exceeded", "project_spend_limit_exceeded",
             "api_key_spend_limit_exceeded", "organization_usage_limit_exceeded", "usage_limit_exceeded")
    if code in quota or kind in quota:
        issue = {"kind": "quota"}
        message = "OpenAI reports an API quota, credit or spending limit. Check the API project's billing and limits."
    else:
        rate_limited = code in ("rate_limit_exceeded", "slow_down") or kind == "rate_limit_error"
        now = datetime.now(UTC)
        retry_after = error.headers.get("Retry-After") if error.headers else None
        try:
            if retry_after and retry_after.isascii() and retry_after.isdigit():
                retry_at = now + timedelta(seconds=int(retry_after))
            elif retry_after:
                retry_at = parsedate_to_datetime(retry_after)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=UTC)
            else:
                retry_at = now + timedelta(seconds=30)
        except (OverflowError, ValueError, TypeError):
            retry_at = now + timedelta(seconds=30)
        issue = {"kind": "rate_limit" if rate_limited else "unknown_429",
                 "retry_at": stamp(max(now, retry_at))}
        message = ("OpenAI temporarily limited requests. Try again after the wait."
                   if rate_limited else
                   "OpenAI returned HTTP 429 without a recognized reason. Wait before retrying and check API usage if it persists.")
    return ProviderFailure("provider_error", message, issue)


def ask_openai(snapshot, questions, image=None, context=None):
    api_key = setting("OPENAI_API_KEY", "OPEN_API_KEY")
    if not api_key or not api_key.strip():
        raise ProviderFailure("provider_unconfigured", "Set OPENAI_API_KEY in the backend environment.")
    evidence = {"snapshot_id": snapshot["id"], **snapshot["facts"]}
    if context:
        evidence["review"] = context
    parts = [{"type": "input_json", "data": evidence}]
    if image:
        parts.append({"type": "input_image", "image_url": image})
    payload = {
        "model": MODEL,
        "input": [{"role": "user", "content": parts}],
        "questions": questions,
    }
    request = Request("https://api.openai.com/v1/decisions", data=json.dumps(payload).encode(),
                      headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=20) as response:
            return json.load(response)
    except HTTPError as error:
        try:
            if error.code == 429:
                raise _openai_429(error) from None
            status = "timeout" if error.code in (408, 504) else "provider_error"
            raise ProviderFailure(status, f"OpenAI returned HTTP {error.code}.") from None
        finally:
            error.close()
    except (TimeoutError, URLError, OSError, TransportError) as error:
        timeout = isinstance(error, TimeoutError) or isinstance(getattr(error, "reason", None), TimeoutError)
        raise ProviderFailure("timeout" if timeout else "provider_error",
                              "The OpenAI request timed out." if timeout else "Could not reach OpenAI.") from None
    except (ValueError, UnicodeError):
        raise ProviderFailure("malformed_answer", "OpenAI returned an unreadable response.") from None


def _call_role(role, ask, snapshot, image, context=None):
    role["call"] = "attempted"
    role["called_at"] = stamp(datetime.now(UTC))
    try:
        response = ask(snapshot, role["questions"], image, context)
        role["call"] = "returned"
        rows = response.get("answers") if isinstance(response, dict) else None
        if (not isinstance(rows, list) or len(rows) != len(role["questions"])
                or any(not isinstance(row, dict) for row in rows)):
            raise ProviderFailure("malformed_answer", "The provider did not return an answer list.")
        if isinstance(response.get("id"), str):
            role["provider_decision_id"] = response["id"]
        errors = []
        refused = []
        for question in role["questions"]:
            name = question["name"]
            matches = [row for row in rows if isinstance(row, dict) and row.get("name") == name]
            answer = matches[0] if len(matches) == 1 else {}
            choice = answer.get("choice")
            if answer.get("type") == "refusal":
                refused.append(name)
            elif answer.get("type") == "choice" and choice in [item["value"] for item in question["choices"]]:
                role["answers"][name] = choice
                probabilities = answer.get("probabilities")
                if isinstance(probabilities, list):
                    for entry in probabilities:
                        if not isinstance(entry, dict) or entry.get("value") != choice:
                            continue
                        probability = entry.get("probability")
                        if type(probability) in (int, float) and 0 <= probability <= 1:
                            role.setdefault("probabilities", {})[name] = probability
                            break
            else:
                errors.append(name)
        if refused:
            raise ProviderFailure("provider_refusal", "The provider declined: " + ", ".join(refused) + ".")
        if errors:
            raise ProviderFailure("malformed_answer", "Missing or invalid answers: " + ", ".join(errors) + ".")
        role["status"] = "valid"
    except ProviderFailure as error:
        if error.status == "provider_unconfigured":
            role["call"] = "not_sent"
            role["called_at"] = None
        role.update(status=error.status, explanation=str(error))
        if error.issue:
            role["provider_issue"] = error.issue


def _validate(action, facts):
    account = facts["account"]
    if "option_plan" in facts:
        plan=facts["option_plan"]
        if action=="wait":
            return None,None
        if action!=plan.get("action"):
            return None,"Only the checked option candidate or wait is allowed."
        return plan["quantity"],None
    shares, size = account["shares"], facts["order_size"]
    sell_size = facts.get("sell_size", size)
    if action == "buy" and shares and facts.get("risk_level") == "conservative":
        return None, "Conservative automation only buys when this position is flat."
    if action == "buy" and Decimal(account["cash"]) < size * Decimal(str(facts["close"])):
        return None, "Cash at the snapshot close does not cover the configured share quantity."
    if action == "sell" and shares < sell_size:
        return None, "The position is smaller than the configured sale size."
    if action in ("hold", "close") and shares == 0:
        return None, "This action requires an open position."
    if action == "wait" and shares != 0:
        return None, "Wait requires a flat position."
    expected = {"buy": "up", "sell": "down", "close": "down"}.get(action)
    if expected and facts["sma"]["crossover"] != expected:
        return None, f"{action.capitalize()} requires a confirmed {expected} SMA crossover."
    return {"buy": size, "sell": sell_size, "close": shares}.get(action), None


def _role(provider, model, questions):
    return {"provider": provider, "model": model, "call": "not_sent", "status": "not_run", "called_at": None,
            "questions": questions, "answers": {}, "provider_decision_id": None, "explanation": None}


def _review_result(result, snapshot, image_url, ask):
    facts = snapshot["facts"]
    sma = facts["sma"]
    evidence = (f"{facts['symbol']} {facts['interval']} closed at {facts['close']} with "
                f"short/long SMA {sma['short']}/{sma['long']} and {sma['crossover'] or 'no'} crossover. "
                f"Paper cash was {facts['account']['cash']} with {facts['account']['shares']} shares.")
    analyst, reviewer = result["analyst"], result["reviewer"]
    _call_role(analyst, ask, snapshot, image_url)
    result.update(model_call=analyst["call"], provider_decision_id=analyst["provider_decision_id"])
    if analyst["status"] != "valid":
        result.update(status=analyst["status"], explanation=f"{evidence} {analyst['explanation']}")
        return
    action = analyst["answers"]["action" if image_url else QUESTION_NAME]
    if facts.get("mixed"):
        facts=dict(facts)
        result["facts"]=facts
        if action=="option":
            action=facts["option_plan"]["action"]
            evidence+=" Selected option."
        else:
            facts.pop("option_plan")
            evidence+=" Selected share rules."
    result["proposal"] = action
    result["probability"] = analyst.get("probabilities", {}).get("action" if image_url else QUESTION_NAME)
    quantity, reason = _validate(action, facts)
    if "option_plan" in facts:
        plan=facts["option_plan"]
        evidence+=" "+(f"{plan['action']} {plan['quantity']} {plan['code']} at limit {plan['limit']}." if plan.get("action") else plan["reason"])
    elif action == "buy":
        cost = facts["order_size"] * Decimal(str(facts["close"]))
        evidence += f" The proposed {facts['order_size']} share(s) cost {cost} at the snapshot close."
    visual_status = None
    if image_url:
        claim = analyst["answers"]["crossover"]
        actual = sma["crossover"] or "none"
        if claim == "unreadable" or analyst["answers"]["evidence"] == "insufficient":
            visual_status = "insufficient_visual_evidence"
        elif claim != actual:
            visual_status = "conflicting_signal"
        result["visual_comparison"] = {"model": claim, "calculated": actual, "status": visual_status or "matches"}
        evidence += f" The analyst reported {claim}; Python calculated {actual}."
    analyst["explanation"] = evidence
    _call_role(reviewer, ask, snapshot, image_url, {
        "proposal": action, "analyst_answers": analyst["answers"], "recorded_evidence": evidence,
        "backend_rule_result": reason or visual_status or "passed",
    })
    verdict = reviewer["answers"].get("verdict")
    status = "valid"
    detail = ""
    if reviewer["status"] != "valid":
        status, detail = f"review_{reviewer['status']}", reviewer["explanation"]
    else:
        reviewer["explanation"] = evidence + f" Reviewer verdict: {verdict}."
        if reason:
            status, detail = "invalid_proposal", reason
        elif visual_status:
            status, detail = visual_status, "Recapture the chart with a readable view through the selected candle."
        elif verdict != "accept":
            status, detail = "review_rejected", f"Reviewer verdict: {verdict}."
    result.update(
        status=status, quantity=quantity, explanation=f"{evidence} {detail}".strip(),
        eligible_for_paper_order=(status == "valid" and quantity is not None and
                                  facts["market_data"] == "recorded" and facts["account"]["book"] is not None),
    )


def request_decision(db_path, snapshot_id, ask=ask_openai, *, provider="OpenAI", model=MODEL, image_url=None):
    snapshot = get_snapshot(db_path, snapshot_id)
    result = {
        "id": str(uuid4()), "snapshot_id": snapshot_id, "facts": snapshot["facts"] if snapshot else None,
        "provider": provider, "model": model, "provider_decision_id": None, "model_call": "not_sent",
        "proposal": None, "quantity": None, "eligible_for_paper_order": False,
        "analyst": _role(provider, model, _analyst_questions(image_url is not None)),
        "reviewer": _role(provider, model, [_question(
            "verdict", f"Independently review the analyst proposal using the frozen evidence. {STRATEGY} "
            "Reject an unaffordable buy, unsupported or unreadable signals, and position-rule violations.", VERDICTS,
        )]),
        "capture": None, "visual_comparison": None,
    }
    if snapshot and "option_plan" in snapshot["facts"]:
        from .option_strategy import RULES
        result["analyst"]["questions"][0]=_question("action" if image_url else QUESTION_NAME,RULES,
            {"buy":"Open the proposed long contract.","sell":"Exit the proposed holding.","wait":"No order."})
        result["reviewer"]["questions"]=[_question("verdict",RULES,VERDICTS)]
    if snapshot and snapshot["facts"].get("mixed"):
        plan=snapshot["facts"]["option_plan"]
        choices=dict(CHOICES)
        if plan.get("action"):
            choices["option"]="Use the exact checked option_plan instead of shares."
        rules=("Choose at most one instrument. Compare existing shares, long contracts, cash and risk. "
               "For shares: "+STRATEGY+" For option only: approve the supplied premium, direction and size "
               "or abstain. Up opens a call, down opens a put, opposite holdings exit first. "
               "Never write contracts. Reject conflicting exposure or unsupported trades.")
        result["analyst"]["questions"][0]=_question("action" if image_url else QUESTION_NAME,rules,choices)
        result["reviewer"]["questions"]=[_question("verdict",rules,VERDICTS)]
    if snapshot and snapshot["facts"].get("handoff"):
        for role in ("analyst","reviewer"):
            question=result[role]["questions"][0]
            question["instructions"]+=" Compare the previous outcome and intervening bars with current exposure. Treat missing bars as unknown. Only the current crossover can authorize a new order."
    png = None
    if image_url is not None:
        try:
            decoded, tag = decode_capture(image_url)
            if not snapshot or tag != snapshot_id:
                raise ProviderFailure("capture_mismatch", "The PNG belongs to a different snapshot. Recapture the chart.")
            png = decoded
            result["capture"] = {"url": f"/api/decisions/{result['id']}/capture",
                                 "snapshot_id": snapshot_id, "sha256": sha256(png).hexdigest()}
        except ValueError as error:
            result.update(status="invalid_capture", explanation=str(error))
        except ProviderFailure as error:
            result.update(status=error.status, explanation=str(error))
    if "status" not in result:
        if not snapshot or snapshot["missing"]:
            result.update(status="missing_input", explanation=(
                "Missing evidence: " + ", ".join(snapshot["missing"]) + "."
                if snapshot else "An existing snapshot ID is required."
            ))
        else:
            _review_result(result, snapshot, image_url, ask)
    with transaction(db_path) as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS decisions (
                id TEXT PRIMARY KEY, decision_json TEXT NOT NULL CHECK (json_valid(decision_json))
            )
        """)
        connection.execute("INSERT INTO decisions VALUES (?, ?)", (result["id"], json.dumps(result)))
        if png is not None:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS decision_captures (
                    decision_id TEXT PRIMARY KEY REFERENCES decisions(id),
                    snapshot_id TEXT NOT NULL REFERENCES decision_snapshots(id), png BLOB NOT NULL
                )
            """)
            connection.execute("INSERT INTO decision_captures VALUES (?, ?, ?)", (result["id"], snapshot_id, png))
    return result


def get_capture(db_path, decision_id):
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'decision_captures' AND type = 'table'"
        ).fetchone()
        if exists:
            row = connection.execute("SELECT png FROM decision_captures WHERE decision_id = ?", (decision_id,)).fetchone()
            if row:
                return row[0]
    return None
