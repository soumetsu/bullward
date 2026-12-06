import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
import logging
import os
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from .candles import load_observed_minutes
from .backtest import BacktestRequest, run_backtest
from .chat import ChatError, Question, ask as ask_chat
from .decisions import (
    DecisionRequest, SnapshotRequest, create_snapshot, get_capture, get_decision, get_snapshot, request_decision,
)
from .indicators import (
    IndicatorConfig, IndicatorRequest, IndicatorSettings, available_types, calculate_indicators,
    configurations, save_configuration, update_indicator_window,
)
from .live_feed import LiveFeed, SYMBOL
from .observations import DEFAULT_DB_PATH, initialize_database
from .paper import LIVE_BOOK, advance_replay_account, execute_action, paper_state, process_live_account, replay_account_cursor
from .paper_automation import (
    AutomationAnalysis, AutomationStart, analyze_candle, automation_state, claim_candle,
    start_automation, stop_automation, stop_previous_runs,
)
from .replay import recorded_symbols, replay_step
from .timeframes import aggregate_candles
from .voice import VoiceConnectionError, VoiceRequest, decision_voice_summary, exchange_voice_offer
from .workspace import (
    PortfolioSettings, ProfileSettings, create_portfolio, create_profile, update_portfolio, update_profile, workspace,
)

Interval = Literal["1m", "5m", "15m", "1h", "1d"]
Symbol = Literal["AAPL"]


class PaperOrderRequest(BaseModel):
    request_id: UUID
    action: Literal["buy", "sell", "close", "hold", "wait"]
    quantity: object = None
    book: UUID | Literal["live"] = LIVE_BOOK
    symbol: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^\S+$")] = SYMBOL
    cursor: Annotated[int | None, Field(ge=1, le=2**63 - 1)] = None


async def watch_paper_account(database):
    while True:
        try:
            await asyncio.to_thread(process_live_account, database)
        except Exception:
            logging.getLogger(__name__).exception("Paper account processing failed")
        await asyncio.sleep(1)


@asynccontextmanager
async def lifespan(app):
    database = Path(os.environ.get("INVEST_OBSERVATIONS_DB", DEFAULT_DB_PATH))
    app.state.feed = LiveFeed(database)
    tasks = []
    enabled = os.environ.get("INVEST_LIVE_FEED", "1") != "0"
    if enabled or not database.exists():
        await asyncio.to_thread(initialize_database, database)
    await asyncio.to_thread(stop_previous_runs, database)
    if enabled:
        tasks = [
            asyncio.create_task(app.state.feed.run()),
            asyncio.create_task(watch_paper_account(database)),
        ]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task


app = FastAPI(title="Project 4 Invest API", lifespan=lifespan)
app.state.source_label = os.environ.get("INVEST_SOURCE_LABEL", "Webull")


@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


def market_history(db_path, symbol, interval):
    as_of = datetime.now(UTC)
    minutes, source_time = load_observed_minutes(db_path, symbol, as_of=as_of)
    return aggregate_candles(minutes, interval, as_of), source_time


@app.get("/api/history")
def chart_history(symbol: Symbol = SYMBOL, interval: Interval = "1m"):
    rows, source_time = market_history(app.state.feed.db_path, symbol, interval)
    return {
        "symbol": symbol, "interval": interval, "source": app.state.source_label,
        "latest_source_ms": source_time, "candles": rows,
    }


@app.get("/api/replay/symbols")
def replay_symbols():
    return {
        "source": app.state.source_label,
        "symbols": recorded_symbols(app.state.feed.db_path),
        "feed_status": app.state.feed.status,
    }


@app.get("/api/replay")
@app.post("/api/replay")
def replay(
    request: Request,
    symbol: Annotated[str, Query(min_length=1, max_length=64, pattern=r"^\S+$")],
    start: datetime, end: datetime, interval: Interval = "1m",
    after_id: Annotated[int | None, Query(ge=1, le=9_223_372_036_854_775_807)] = None,
    through_id: Annotated[int | None, Query(ge=0, le=9_223_372_036_854_775_807)] = None,
    book: UUID | None = None,
    source: str | None = None,
    step: Literal["receipt", "minute", "current"] = "receipt",
):
    database = app.state.feed.db_path
    try:
        symbol = symbol.upper()
        advance = request.method == "POST"
        stored, pending = replay_account_cursor(database, str(book), symbol) if book else (None, False)
        if advance:
            if book is None or after_id is None or through_id is None:
                raise ValueError("A paper replay account and its current observation are required.")
            if step == "current":
                raise ValueError("Restore a replay with GET.")
            if pending:
                step = "receipt"
        elif step == "current" and stored is not None:
            after_id = stored
        frame = replay_step(database, symbol, start, end, "1m" if advance else interval,
                            after_id, through_id, source=source, step=step)
        if advance and frame["observation"]:
            observation = frame["observation"]
            advance_replay_account(database, str(book), symbol, after_id, observation["id"],
                                   frame["candles"], skipping=step == "minute")
            if interval != "1m":
                frame["candles"] = aggregate_candles(frame["candles"], interval,
                                                     datetime.fromisoformat(observation["received_at"]))
        frame["has_account"] = stored is not None
        return frame
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.get("/api/indicators")
def indicator_catalog():
    return {"types": available_types(), "configured": configurations(app.state.feed.db_path)}


@app.post("/api/backtest")
def backtest(settings: BacktestRequest):
    try:
        return run_backtest(app.state.feed.db_path, settings)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/indicators")
def create_indicator(config: IndicatorConfig):
    try:
        return save_configuration(app.state.feed.db_path, config)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/indicators/calculate")
def indicators(request: IndicatorRequest):
    try:
        return calculate_indicators(request, configurations(app.state.feed.db_path))
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.patch("/api/indicators/{indicator_id}")
def edit_indicator_window(indicator_id: Annotated[int, Field(ge=1, le=2**63 - 1)], settings: IndicatorSettings):
    try:
        return update_indicator_window(app.state.feed.db_path, indicator_id, settings)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.get("/api/workspace")
def read_workspace():
    return workspace(app.state.feed.db_path)


@app.post("/api/profiles", status_code=201)
def add_profile(settings: ProfileSettings):
    return create_profile(app.state.feed.db_path, settings)


@app.patch("/api/profiles/{profile_id}")
def edit_profile(profile_id: UUID, settings: ProfileSettings):
    try:
        return update_profile(app.state.feed.db_path, str(profile_id), settings)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/api/profiles/{profile_id}/portfolios", status_code=201)
def add_portfolio(profile_id: UUID, settings: PortfolioSettings):
    try:
        return create_portfolio(app.state.feed.db_path, str(profile_id), settings)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.patch("/api/profiles/{profile_id}/portfolios/{book}")
def edit_portfolio(profile_id: UUID, book: UUID | Literal["live"], settings: PortfolioSettings):
    try:
        return update_portfolio(app.state.feed.db_path, str(profile_id), str(book), settings)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.get("/api/paper")
def paper_account(book: UUID | Literal["live"] = LIVE_BOOK, symbol: str = SYMBOL):
    return paper_state(app.state.feed.db_path, str(book), SYMBOL if book == LIVE_BOOK else symbol.upper())


@app.post("/api/paper/orders")
def submit_paper_order(order: PaperOrderRequest):
    if order.book == LIVE_BOOK and (order.symbol.upper() != SYMBOL or order.cursor is not None):
        raise HTTPException(status_code=422, detail="The live paper account uses AAPL observations.")
    try:
        return execute_action(app.state.feed.db_path, str(order.book), order.symbol.upper(),
                              order.action, str(order.request_id), order.quantity, order.cursor)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.post("/api/decision-snapshots", status_code=201)
def freeze_decision_snapshot(selection: SnapshotRequest):
    try:
        return create_snapshot(app.state.feed.db_path, selection, app.state.source_label)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/paper/automation/start", status_code=201)
def start_paper_automation(settings: AutomationStart):
    try:
        return start_automation(app.state.feed.db_path, settings)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.get("/api/paper/automation/{run_id}")
def read_paper_automation(run_id: UUID):
    try:
        return automation_state(app.state.feed.db_path, str(run_id))
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/api/paper/automation/{run_id}/stop")
def stop_paper_automation(run_id: UUID):
    try:
        return stop_automation(app.state.feed.db_path, str(run_id))
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/api/paper/automation/{run_id}/candles")
def prepare_paper_candle(run_id: UUID, selection: SnapshotRequest):
    try:
        return claim_candle(app.state.feed.db_path, str(run_id), selection, app.state.source_label)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.post("/api/paper/automation/{run_id}/jobs/{job_id}/analyze")
def analyze_paper_candle(run_id: UUID, job_id: UUID, request: AutomationAnalysis):
    try:
        return analyze_candle(app.state.feed.db_path, str(run_id), str(job_id), request, request_decision)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.get("/api/decision-snapshots/{snapshot_id}")
def read_decision_snapshot(snapshot_id: UUID):
    snapshot = get_snapshot(app.state.feed.db_path, str(snapshot_id))
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Decision snapshot not found.")
    return snapshot


@app.post("/api/decisions", status_code=201)
def decide(request: DecisionRequest | None = None):
    snapshot_id = str(request.snapshot_id) if request and request.snapshot_id else None
    return request_decision(app.state.feed.db_path, snapshot_id, image_url=request.image_url if request else None)


@app.get("/api/decisions/{decision_id}")
def read_decision(decision_id: UUID):
    decision = get_decision(app.state.feed.db_path, str(decision_id))
    if decision is None:
        raise HTTPException(status_code=404, detail="Decision not found.")
    return decision


@app.get("/api/decisions/{decision_id}/capture")
def read_decision_capture(decision_id: UUID):
    png = get_capture(app.state.feed.db_path, str(decision_id))
    if png is None:
        raise HTTPException(status_code=404, detail="Chart capture not found.")
    return Response(png, media_type="image/png", headers={"X-Content-Type-Options": "nosniff"})


@app.get("/api/decisions/{decision_id}/voice-summary")
def read_voice_summary(decision_id: UUID):
    summary = decision_voice_summary(app.state.feed.db_path, str(decision_id))
    if summary is None:
        raise HTTPException(status_code=404, detail="Decision not found.")
    return summary


def require_local_dashboard(request: Request):
    origin = request.headers.get("origin")
    if origin:
        try:
            parsed = urlsplit(origin)
            allowed = parsed.scheme in ("http", "https") and parsed.hostname in ("localhost", "127.0.0.1", "::1")
        except ValueError:
            allowed = False
        if not allowed:
            raise HTTPException(status_code=403, detail="Use the local dashboard.")


@app.post("/api/decisions/{decision_id}/chat")
def discuss(decision_id: UUID, question: Question, request: Request, response: Response):
    require_local_dashboard(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        return ask_chat(read_voice_summary(decision_id), question)
    except ChatError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error


@app.post("/api/voice/sessions", status_code=201)
def start_voice_session(offer: VoiceRequest, request: Request, response: Response):
    require_local_dashboard(request)
    summary = read_voice_summary(offer.decision_id)
    try:
        result = exchange_voice_offer(summary, offer.sdp)
    except VoiceConnectionError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error
    response.headers["Cache-Control"] = "no-store"
    return result


@app.websocket("/api/candles/live")
async def live_candles(socket: WebSocket, symbol: Symbol = SYMBOL, interval: Interval = "1m"):
    await socket.accept()
    feed = socket.app.state.feed
    previous = None
    last_status = None
    try:
        while True:
            rows, source_time = await asyncio.to_thread(market_history, feed.db_path, symbol, interval)
            current = {row["candle"]["timestamp"]: row for row in rows}
            metadata = (feed.status, source_time)
            initial = previous is None
            updated = rows if initial else [row for key, row in current.items() if previous.get(key) != row]
            removed = [] if initial else sorted(previous.keys() - current.keys())
            if initial or updated or removed or metadata != last_status:
                await socket.send_json({
                    "type": "snapshot" if initial else "update",
                    "symbol": symbol, "interval": interval, "source": socket.app.state.source_label,
                    "feed_status": metadata[0], "latest_source_ms": metadata[1],
                    "candles": updated, "removed": removed,
                })
            previous, last_status = current, metadata
            try:
                incoming = await asyncio.wait_for(socket.receive(), timeout=1)
            except TimeoutError:
                continue
            if incoming["type"] == "websocket.disconnect":
                break
    except WebSocketDisconnect:
        pass
