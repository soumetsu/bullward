import asyncio
import csv
from .lists import router as lists_router
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing, suppress
import sqlite3
from datetime import UTC, datetime
import re
from functools import partial
import logging
import os
from pathlib import Path
import time
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import Body, FastAPI, Path as Path_, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from . import arena_runner, spy_research, corporate_actions, corporate_action_routes, option_history, option_history_routes
from .candles import load_observed_minutes
from .backtest import BacktestRequest, resolve_strategy, run_backtest_async, strategy_catalog
from .benchmarks import benchmarks
from . import ai_router, ai_routes, auth, daily_history_sync, history, stocks, venues, option_routes, analyzer_routes, quick_scanner, quote_view
from .chart_agent import ChartAgentRequest, run_chart_agent
from .chat import ChatError, Question, ask as ask_chat
from .decisions import (
    DecisionRequest, SnapshotRequest, create_snapshot, get_capture, get_decision, get_snapshot, request_decision,
)
from .brokers import routes as broker_routes, service as broker_service
from .database import BARS, migrate_database
from .demo import router as demo_router
from .indicators import IndicatorRequest, calculate_indicators
from .live_feed import LiveFeed, SYMBOL, make_stream_adapter, schwab_stream_ok
from .market_bars import Session, merge_minutes
from .overview import coverage, market_session
from .webull import check_paper
from .paper import cancel_manual, closed_positions, fill_paused_order
from .observations import DEFAULT_DB_PATH, SOURCE as OBSERVATION_SOURCE
from .paper import watched_symbols, LIVE_BOOK, advance_replay_account, execute_action, paper_state, process_live_account, replay_account_cursor
from .automation_engine import EntryEngine, automation_symbols
from .paper_automation import (
    AutomationAnalysis, AutomationStart, active_run, analyze_candle, automation_state, claim_candle, finish_exit_work,
    run_exit_engine,
    start_automation, stop_automation, stop_previous_runs, strategy_options,
)
from . import data_source, feed_compare, horizons, market_days, news, news_watch, performance, performance_review, presence, recommend, schwab, webull
from .replay import recorded_symbols, replay_step
from .timeframes import aggregate_candles
from .voice import VoiceConnectionError, VoiceRequest, decision_voice_summary, exchange_voice_offer
from .workspace import (
    Contribution, PortfolioCreate, PortfolioSettings, ProfileSettings, add_contribution, create_portfolio,
    create_profile, delete_portfolio, profile_positions, update_portfolio, update_profile, workspace,
)

Interval = Literal["1m", "5m", "15m", "1h", "1d"]
Symbol = Annotated[str, Query(pattern=r"^[A-Za-z][A-Za-z0-9.\-]{0,15}$")]
TAPE_SYMBOL = re.compile(r"[A-Z][A-Z0-9.\-]{0,15}")


class PaperOrderRequest(BaseModel):
    order_type: Literal["market", "limit", "stop"] = "market"
    trigger_price: str | int | float | None = None
    hours: Literal["regular", "extended", "all_day"] | None = None
    quote_id: Annotated[int | None, Field(ge=1, le=2**63 - 1)] = None
    request_id: UUID
    action: Literal["buy", "sell", "close", "hold", "wait"]
    quantity: object = None
    book: UUID | Literal["live"] = LIVE_BOOK
    symbol: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^\S+$")] = SYMBOL
    cursor: Annotated[int | None, Field(ge=1, le=2**63 - 1)] = None
    keep_automation: bool = Field(default=False, strict=True)   # a sale that must leave automation's shares alone


ORDER_QUOTE_POLL_SECONDS = 3.0


async def poll_order_quotes(application):
    state = application.state
    workers = {}
    bar_workers = {}
    state.quote_feeds = {}
    try:
        while True:
            try:
                wanted = await asyncio.to_thread(watched_symbols, state.feed.db_path)
                wanted.update(symbol for symbol, paper in state.chart_feeds if not paper)
                # Live automation symbols are fed by the backend itself; no browser chart has to stay open.
                automated = await asyncio.to_thread(automation_symbols, state.feed.db_path)
                automated |= await asyncio.to_thread(live_automation.symbols, state.feed.db_path)
                automated.discard(SYMBOL)
                wanted.update(automated)
                wanted.update(await asyncio.to_thread(guided_investing.guided_watch_symbols, state.feed.db_path))
                now = asyncio.get_running_loop().time()
                state.order_views = {key: expiry for key, expiry in state.order_views.items() if expiry > now}
                wanted.update(state.order_views)
                wanted.discard(SYMBOL)
                for symbol in workers.keys() - wanted:
                    state.quote_feeds.pop(symbol, None)
                    task = workers.pop(symbol)
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                for symbol in [symbol for symbol, task in workers.items() if task.done()]:
                    # A feed that ended (it should run forever) is restarted below instead of going silent.
                    task = workers.pop(symbol)
                    error = None if task.cancelled() else task.exception()
                    logging.getLogger(__name__).warning("%s quote feed stopped (%s); restarting.", symbol,
                                                        type(error).__name__ if error else "ended")
                for symbol in wanted - workers.keys():
                    feed = chart_feed(application, symbol, False)
                    state.quote_feeds[symbol] = feed
                    workers[symbol] = asyncio.create_task(feed.run())
                # Minute bars for automated symbols, unless an open chart already refreshes them.
                for symbol in list(bar_workers):
                    if symbol not in automated or bar_workers[symbol].done():
                        task = bar_workers.pop(symbol)
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                for symbol in automated - bar_workers.keys():
                    viewer = state.chart_feeds.get((symbol, False))
                    if (viewer is None or viewer[1] is None) and symbol in state.quote_feeds:
                        bar_workers[symbol] = asyncio.create_task(state.quote_feeds[symbol].run_bars())
            except Exception:
                logging.getLogger(__name__).exception("Order quote polling failed.")
            await asyncio.sleep(ORDER_QUOTE_POLL_SECONDS)
    finally:
        for task in [*workers.values(), *bar_workers.values()]:
            task.cancel()
        await asyncio.gather(*workers.values(), *bar_workers.values(), return_exceptions=True)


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
    paper_database = database.with_name(database.name + ".paper-bars.sqlite3")
    await asyncio.to_thread(migrate_database, database)
    await asyncio.to_thread(migrate_database, paper_database, BARS)
    ai_router.configure(database)  # provider settings and the usage ledger live in the primary database
    await asyncio.to_thread(ai_router.settle_orphan_reservations)   # G22: a previous run's reservations
    live_execution.resume_claims(database)
    retry_live_recovery = False
    try:
        await asyncio.to_thread(live_execution.recover, database)
    except Exception:
        retry_live_recovery = True
        logging.getLogger(__name__).exception("LIVE order recovery failed; Bullward will retry. Cancels remain available.")

    async def recover_live_orders():
        while True:
            await asyncio.sleep(5)
            try:
                await asyncio.to_thread(live_execution.recover, database)
                return
            except Exception:
                logging.getLogger(__name__).exception("LIVE order recovery retry failed.")
    try:
        await asyncio.to_thread(live_automation.recover, database)
    except Exception:       # an arming from before the start is void anyway: the gateway's recovery raised the epoch
        logging.getLogger(__name__).exception("Live automation recovery failed.")
    tasks = []
    enabled = os.environ.get("INVEST_LIVE_FEED", "1") != "0"
    # Quote stream: Webull only when INVEST_WEBULL_STREAM=1 (opt-in, wins). Otherwise the Schwab stream is on by
    # default whenever Schwab is configured (INVEST_SCHWAB_STREAM=0 turns it off; INVEST_DATA_SOURCE=webull too).
    # It serves only while Schwab is authorized and healthy; feeds poll Webull otherwise.
    stream, stream_venue = None, None
    if enabled:
        if os.environ.get("INVEST_WEBULL_STREAM") == "1":
            stream = await make_stream_adapter("webull")
            stream_venue = "webull" if stream is not None else None
        if stream is None and schwab_stream_wanted():
            stream = await make_stream_adapter("schwab")
            stream_venue = "schwab" if stream is not None else None
    app.state.stream_venue = stream_venue
    app.state.feed = LiveFeed(database, stream=stream, stream_venue=stream_venue,
                              stream_ok=schwab_stream_ok if stream_venue == "schwab" else None)
    # Worker threads (exit engine, option strategies) reach the pooled Schwab client through this loop.
    data_source.get_resolver().bind_loop(asyncio.get_running_loop())
    app.state.paper_feed = LiveFeed(paper_database)
    schwab_stop = asyncio.Event()
    app.state.live_enabled = enabled
    app.state.chart_feeds = {}
    app.state.order_views = {}
    await asyncio.to_thread(stop_previous_runs, database)
    if enabled:
        from . import standing
        await asyncio.to_thread(standing.arm, database)
        engine = EntryEngine(database, app.state.source_label)
        # Reconcile entries left by downtime before the ledger can consume a fresh print.
        tasks = [
            asyncio.create_task(venues.monitor(database)),
            asyncio.create_task(run_exit_engine(database)),
        ]
        try:
            await asyncio.to_thread(engine.recover)
        except Exception:
            from .run_pause import block_recovery_entries
            block_recovery_entries(database)
            logging.getLogger(__name__).exception("Automation entry recovery failed; exits remain active.")
        else:
            tasks.append(asyncio.create_task(engine.run()))
        tasks.extend([
            asyncio.create_task(watch_paper_account(database)),
            asyncio.create_task(app.state.feed.run()),
            asyncio.create_task(poll_order_quotes(app)),
            asyncio.create_task(app.state.feed.run_bars()),
            asyncio.create_task(app.state.paper_feed.run_bars(paper=True)),
            asyncio.create_task(quick_scanner.run(database)),
            asyncio.create_task(standing.supervise(database)),
            asyncio.create_task(news_watch.run(database)),
            asyncio.create_task(performance.run(database)),   # Prompt 96: trade journal and digest, own worker
            asyncio.create_task(performance_review.run(database)),   # Prompt 96: Tier-2 daily review, out of band
            asyncio.create_task(daily_history_sync.run(database)),
            asyncio.create_task(corporate_actions.run(database)),
            asyncio.create_task(option_history.run(database)),
            asyncio.create_task(spy_research.run(database)),
            asyncio.create_task(arena_runner.run(database)),
            asyncio.create_task(live_automation.Engine(database).run()),
            asyncio.create_task(markets_engine.run_engine_loop(database)),  # Prompt 100: multi-asset PAPER engine
        ])
        if stream_venue == "schwab" or os.environ.get("INVEST_SCHWAB_STREAM") == "1":
            # Keep the 30-minute Schwab access token ahead of expiry while streaming (no-op until authorized).
            tasks.append(asyncio.create_task(schwab.get_client().keep_fresh(schwab_stop)))
    if retry_live_recovery:
        tasks.append(asyncio.create_task(recover_live_orders()))
    try:
        yield
    finally:
        await _shutdown(tasks, schwab_stop)


SHUTDOWN_DRAIN_SECONDS = 15.0


async def _shutdown(tasks, schwab_stop):
    """Prompt 87 (H11, R1 G10): stop new work, collect every task's result (one failure never skips the rest),
    let in-flight worker threads (exit checks, broker reconciliation, ledger polls) finish within a bound while the
    resolver and clients they use still exist, then close every client unconditionally."""
    log = logging.getLogger(__name__)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SHUTDOWN_DRAIN_SECONDS   # AC-6: one budget for every phase below, not one per phase

    def remaining():
        return max(0.0, deadline - loop.time())

    schwab_stop.set()
    try:
        # AC2-4: wait_for would wait out the refresh's own cancellation; a timed wait keeps it inside the budget.
        refresh = asyncio.ensure_future(recommend.REFRESH.shutdown())
        if not (await asyncio.wait({refresh}, timeout=remaining()))[0]:
            log.warning("The recommendation refresh was still stopping when the shutdown budget ran out.")
        tasks = [*tasks, refresh]
        for task in tasks:
            task.cancel()
        remaining_before_live_drain = remaining()
        if not await live_execution.drain(25.0):
            log.warning("LIVE orders were still recording their receipts when the drain timed out.")
        deadline = loop.time() + remaining_before_live_drain
        # A cancelled task may itself wait on its worker thread (the standing supervisor, the scanner): bound it.
        done, pending = await asyncio.wait(tasks, timeout=remaining()) if tasks else (set(), set())
        for task in done:
            if not task.cancelled() and task.exception() is not None:
                log.error("A background task had failed before shutdown (%s).", type(task.exception()).__name__)
        if pending:
            log.warning("%d background task(s) were still stopping when the shutdown budget ran out.", len(pending))
        if not await history.drain(timeout=min(2.0, remaining())):
            log.warning("In-flight history fetches were still stopping when the shutdown budget ran out.")
        # Cancelling a task cannot stop a thread it was awaiting; wait for those threads (some use the Webull lanes)
        # within what is left, keeping a reserve for the exit work and the lanes below.
        reserve = min(4.0, remaining() / 3)
        try:
            await loop.shutdown_default_executor(max(0.01, remaining() - reserve))
        except Exception as error:   # noqa: BLE001 - shutdown must still close the clients below
            log.warning("Worker threads did not drain cleanly (%s).", type(error).__name__)
        # AE-12: exit orders already under way finish, then the Webull lanes close (queued requests end unsent, a
        # running one may finish). The default executor is shut, so both blocking waits run on a one-off thread.
        closer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="shutdown")
        try:
            with suppress(Exception):
                lanes = min(2.0, remaining() / 2)
                if not await loop.run_in_executor(closer, finish_exit_work, max(0.0, remaining() - lanes)):
                    log.warning("Exit work was still running when the shutdown budget ran out.")
            with suppress(Exception):
                if not await loop.run_in_executor(closer, partial(webull.close_http_client, timeout=remaining())):
                    log.warning("A Webull request was still running when the shutdown budget ran out.")
        finally:
            closer.shutdown(wait=False)
    finally:
        data_source.get_resolver().bind_loop(None)
        # AE3-2: every closer shares what is left of the budget. A lane that outlived the bounded close above is
        # already refused new work; waiting on it again here (aclose polls until its thread ends) would overrun.
        closers = [asyncio.ensure_future(close()) for close in (broker_service.get_service().aclose, news.aclose,
                                                                schwab.get_client().aclose, webull.aclose_http_client)]
        done, pending = await asyncio.wait(closers, timeout=max(0.01, remaining()))
        for closer_task in pending:
            closer_task.cancel()
        for closer_task in done:
            if not closer_task.cancelled() and closer_task.exception() is not None:
                log.warning("A client did not close cleanly (%s).", type(closer_task.exception()).__name__)
        if pending:
            log.warning("%d client(s) were still closing when the shutdown budget ran out.", len(pending))


def schwab_stream_wanted():
    """Schwab stream default-on: unless INVEST_SCHWAB_STREAM=0 or INVEST_DATA_SOURCE=webull, and only when
    Schwab credentials are configured (authorization is checked continuously by LiveFeed.stream_ok)."""
    flag = os.environ.get("INVEST_SCHWAB_STREAM")
    if flag == "0":
        return False
    if flag == "1":
        return True
    return data_source.configured_mode() != "webull" and schwab.configured()


app = FastAPI(title="Project 4 Invest API", lifespan=lifespan)
app.state.source_label = os.environ.get("INVEST_SOURCE_LABEL", "Webull")


app.include_router(lists_router)
app.include_router(option_routes.router)
from . import paper_order_routes  # noqa: E402  Prompt 94: local and Webull paper order modify and cancel
app.include_router(paper_order_routes.router)
app.include_router(analyzer_routes.router)
app.include_router(ai_routes.router)
from . import selection_routes  # noqa: E402  Prompt 78 E strategy selection routes
app.include_router(selection_routes.router)
from . import pause_routes  # noqa: E402  Prompt 79 E2 pause and resume routes
app.include_router(pause_routes.router)
app.include_router(demo_router)
from . import compare, imports, standing_routes  # noqa: E402
app.include_router(compare.router)
app.include_router(standing_routes.router)
app.include_router(imports.router)
from . import live_execution, live_order_routes, live_routes  # noqa: E402  Prompt 87 C-be and E-be: LIVE accounts, locked orders
from . import live_automation, live_automation_routes  # noqa: E402  Prompt 87 F: live automation, locked
app.include_router(live_routes.router)
app.include_router(live_order_routes.router)
app.include_router(live_automation_routes.router)
app.include_router(broker_routes.router)
from . import arena_routes, guided_investing, guided_routes  # noqa: E402  Prompt 93C/93D: shadow arena, guided investing
from . import performance_routes, sim_lab_routes  # noqa: E402  Prompt 96/98: performance journal, causal lab
from .markets import engine as markets_engine, routes as markets_routes  # noqa: E402  Prompt 100: multi-asset PAPER
app.include_router(performance_routes.router)
app.include_router(arena_routes.router)
app.include_router(guided_routes.router)
app.include_router(sim_lab_routes.router)
app.include_router(corporate_action_routes.router)
app.include_router(option_history_routes.router)
app.include_router(spy_research.router)
app.include_router(markets_routes.router)
app.dependency_overrides[broker_routes.get_live_scope] = live_routes.live_scope
app.add_middleware(live_routes.EnvironmentGuard)

# Prompt 87 (G20): bump when the browser/backend contract changes, together with frontend/src/apiRevision.js, so a
# page served by a newer or older Vite build than the running backend says so instead of failing confusingly.
API_REVISION = 103


@app.get("/api/health")
async def health() -> dict:
    return {"status": "ok", "api_revision": API_REVISION}


@app.get("/api/market/days")
async def special_market_days() -> dict:
    """Notices when the market is closed or closes early today or on the next weekday."""
    return await market_days.current()


_feed_compare_lock = asyncio.Lock()


@app.get("/api/feeds/compare")
async def compare_feeds(
    request: Request,
    symbols: Annotated[str, Query(min_length=1, max_length=200)] = "AAPL,SPY",
    seconds: Annotated[float, Query(ge=feed_compare.MIN_SECONDS, le=feed_compare.MAX_SECONDS)] = 30,
    options: bool = False,
):
    """Read-only side-by-side sample of every configured feed. One run at a time; never blocks the loop."""
    require_local_dashboard(request)
    try:
        parsed = feed_compare.parse_symbols(symbols)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    if _feed_compare_lock.locked():
        raise HTTPException(409, "A feed comparison is already running.")
    async with _feed_compare_lock:
        result = await feed_compare.compare_feeds(parsed, seconds, options=options)
    return {**result, "markdown": feed_compare.render_markdown(result)}


@app.get("/api/benchmarks")
def dashboard_benchmarks():
    return benchmarks()


@app.get("/api/stocks/search")
def search_stocks(q: Annotated[str, Query(min_length=1, max_length=100)]):
    return stocks.search(q)


@app.get("/api/stocks/details")
def stock_details(symbol: Symbol, paper: bool = False):
    return {**stocks.details(symbol.upper(), paper), "sessions": True}


@app.get("/api/stocks/tape")
def stock_tape(symbols: Annotated[str, Query(min_length=1, max_length=700)], viewer: bool = False):
    wanted = list(dict.fromkeys(item.strip().upper() for item in symbols.split(",") if item.strip()))
    if viewer:
        if not wanted or len(wanted) > 12:
            raise HTTPException(422, "Choose 1 to 12 symbols.")
        for symbol in wanted:
            if not TAPE_SYMBOL.fullmatch(symbol) or quote_view.is_contract(symbol):
                try:
                    if schwab.parse_option(symbol)["symbol"] != symbol:
                        raise ValueError("Use compact option codes.")
                except ValueError:
                    raise HTTPException(422, "Invalid contract or stock symbol.") from None
        return quote_view.viewer(wanted, app.state.feed.db_path)
    if not wanted or len(wanted) > stocks.TAPE_MAX or not all(TAPE_SYMBOL.fullmatch(item) for item in wanted):
        raise HTTPException(422, f"Send 1 to {stocks.TAPE_MAX} comma-separated stock symbols.")
    return stocks.tape(wanted)


@app.get("/api/stocks/logo")
def stock_logo(symbol: Symbol):
    image = stocks.logo(symbol.upper())
    if image is None:
        raise HTTPException(404, "Logo unavailable")
    return Response(image, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


def chart_minutes(db_path, symbol, session):
    as_of = datetime.now(UTC)
    with closing(sqlite3.connect(db_path)) as db:
        minutes, source_time = load_observed_minutes(db_path, symbol, as_of=as_of, connection=db)
        minutes = merge_minutes(db, symbol, minutes, session, as_of, as_of)
    return minutes, source_time, as_of


def market_history(db_path, symbol, interval, session="RTH"):
    minutes, source_time, as_of = chart_minutes(db_path, symbol, session)
    return aggregate_candles(minutes, interval, as_of), source_time


def _chart_fingerprint(reader, symbol):
    """Indexed probes of one chart's own inputs (Prompt 87, R1 G15): its newest observation and its stored-bar
    count and latest acquisition. A write that changes neither skips the full rebuild; a new minute still rebuilds."""
    try:
        observed = reader.execute("SELECT id FROM observations WHERE ticker=? ORDER BY source_time_ms DESC, id DESC "
                                  "LIMIT 1", (symbol,)).fetchone()
        # AC-7: a late or revised event has an older source time but is the newest receipt (indexed probe).
        received = reader.execute("SELECT id FROM observations WHERE source=? AND ticker=? "
                                  "ORDER BY received_at_utc DESC, id DESC LIMIT 1", (OBSERVATION_SOURCE, symbol)).fetchone()
        bar = reader.execute("SELECT count(*), max(acquired) FROM webull_bars WHERE symbol=?",   # backfills too
                             (symbol,)).fetchone()
    except sqlite3.Error:
        return None   # unknown: rebuild on every write, as before
    return (observed, received, bar)


def _inserted_since(reader, symbol, since):
    """(newest observation id, whether this symbol gained a row after ``since``). SQLite has one writer, so row ids
    follow commit order: a receipt committed late, with older source and receipt times than the newest, still has a
    higher id (AC2-5). The rowid range covers only rows written since the last check (``+ticker`` keeps the planner on
    it rather than scanning the symbol's whole history)."""
    try:
        high = reader.execute("SELECT max(id) FROM observations").fetchone()[0] or 0
        inserted = since is not None and high > since and reader.execute(
            "SELECT 1 FROM observations WHERE id > ? AND +ticker = ? LIMIT 1", (since, symbol)).fetchone() is not None
    except sqlite3.Error:
        return None, True
    return high, inserted


def _chart_revision(reader, symbol, revision):
    """((data_version, minute, fingerprint, newest id), rebuild?) for one chart socket. Any write or a new minute is
    checked, but only a new minute, a change in this chart's own inputs or a new row for its symbol rebuilds (an
    unknown fingerprint always does)."""
    data_version = reader.execute("PRAGMA data_version").fetchone()[0]
    minute = int(datetime.now(UTC).timestamp()) // 60
    if revision is not None and revision[:2] == (data_version, minute):
        return revision, False
    fingerprint = _chart_fingerprint(reader, symbol)
    high, inserted = _inserted_since(reader, symbol, revision[3] if revision is not None else None)
    stale = (revision is None or minute != revision[1] or fingerprint is None or fingerprint != revision[2]
             or inserted)
    return (data_version, minute, fingerprint, high), stale


def _open_data_version_reader(db_path):
    uri = db_path.resolve().as_uri() + "?mode=ro"
    # Used by one socket at a time from a worker thread (AC-7: the revision probes stay off the event loop).
    connection = sqlite3.connect(uri, uri=True, check_same_thread=False)
    try:
        connection.execute("PRAGMA query_only = ON")
    except BaseException:
        connection.close()
        raise
    return connection


@app.get("/api/history")
def chart_history(symbol: Symbol = SYMBOL, interval: Interval = "1m", session: Session = "RTH", paper: bool = False):
    symbol = symbol.upper()
    feed = chart_feed(app, symbol, paper)
    rows, source_time = market_history(feed.db_path, symbol, interval, session)
    return {
        "symbol": symbol, "interval": interval, "source": "Webull PaperTrade" if paper else app.state.source_label,
        "session": session, "bars_status": feed.bars,
        "latest_source_ms": source_time, "candles": rows,
    }


@app.post("/api/history/refresh", status_code=202)
async def refresh_history(request: Request, paper: bool = False, symbol: Symbol = SYMBOL):
    require_local_dashboard(request)
    feed = chart_feed(app, symbol.upper(), paper)
    feed.refresh.set()
    feed.retry_quote.set()
    return {"requested": True}


def chart_feed(application, symbol, paper):
    state = application.state
    default = state.paper_feed if paper else state.feed
    if symbol == SYMBOL:
        return default
    active = state.chart_feeds.get((symbol, paper))
    if active:
        return active[0]
    if not paper and symbol in getattr(state, "quote_feeds", {}):
        return state.quote_feeds[symbol]
    if not paper and getattr(default, "stream", None) is not None:
        # Share the default feed's stream: one socket for every quote symbol.
        return LiveFeed(default.db_path, symbol, stream=default.stream, stream_venue=default.stream_venue,
                        stream_ok=default.stream_ok, shared=True)
    return LiveFeed(default.db_path, symbol)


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
    if book is not None:
        _authorize_book_write(request, book)   # G2: an owned book's replay cursor and fills are private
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


def _check_backtest(settings):
    if settings.start >= settings.end:
        raise HTTPException(status_code=422, detail="Choose an end after the start.")
    if settings.strategy.strip().lower() != "ai":
        try:
            resolve_strategy(settings.strategy)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error


@app.post("/api/backtest")
async def backtest(settings: BacktestRequest):
    """Run and wait. strategy='ai' awaits the Tier 2 picker first; the bar loop runs in a thread."""
    _check_backtest(settings)
    try:
        return await run_backtest_async(app.state.feed.db_path, settings)
    except (ValueError, sqlite3.Error) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.get("/api/backtest/strategies")
def backtest_strategies():
    defaults = {name: field.default for name, field in BacktestRequest.model_fields.items()
                if not field.is_required() and name not in ("through_id", "strategy_settings")}
    return {**strategy_catalog(), "defaults": defaults}


# Backtest jobs live in memory only (no DDL, no request-path writes); the newest few are kept.
BACKTEST_JOBS: dict[str, dict] = {}
BACKTEST_JOB_LIMIT = 20


async def _run_backtest_job(job, settings, database):
    try:
        job["result"] = await run_backtest_async(database, settings)
        job["status"] = "done"
    except (ValueError, sqlite3.Error) as error:
        job.update(status="error", error=str(error))
    except Exception:  # noqa: BLE001 - report a generic failure; details go to the server log
        logging.getLogger(__name__).exception("Backtest job %s failed", job["id"])
        job.update(status="error", error="The backtest failed unexpectedly.")
    finally:
        job["finished"] = datetime.now(UTC).isoformat()
        job.pop("task", None)


@app.post("/api/backtests", status_code=202)
async def start_backtest(settings: BacktestRequest):
    """Start a backtest without holding the request open; poll GET /api/backtests/{id}."""
    _check_backtest(settings)
    job_id = uuid4().hex
    job = {"id": job_id, "status": "running", "strategy": settings.strategy, "symbol": settings.symbol.upper(),
           "created": datetime.now(UTC).isoformat(), "finished": None, "result": None, "error": None}
    while len(BACKTEST_JOBS) >= BACKTEST_JOB_LIMIT:
        oldest = next((key for key, item in BACKTEST_JOBS.items() if item["status"] != "running"), None)
        if oldest is None:
            raise HTTPException(status_code=429, detail="Too many backtests are running. Try again shortly.")
        BACKTEST_JOBS.pop(oldest)
    BACKTEST_JOBS[job_id] = job
    job["task"] = asyncio.create_task(_run_backtest_job(job, settings, app.state.feed.db_path))
    return {key: job[key] for key in ("id", "status", "strategy", "symbol", "created")}


@app.get("/api/backtests/{job_id}")
def backtest_job(job_id: str):
    job = BACKTEST_JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown or expired backtest.")
    return {key: value for key, value in job.items() if key != "task"}


@app.post("/api/indicators/calculate")
def indicators(request: IndicatorRequest):
    try:
        return calculate_indicators(request)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.get("/api/workspace")
def read_workspace(request: Request, profile_id: UUID | None = None):
    from .workspace import DEFAULT_PROFILE_ID
    db_path = app.state.feed.db_path
    account = auth.account_for_token(db_path, request.cookies.get(auth.COOKIE_NAME))
    owner = account["id"] if account else None
    scope = str(profile_id) if profile_id else owner or DEFAULT_PROFILE_ID
    return workspace(db_path, profile_id=scope, account_id=owner)


def _auth_error(error: auth.AuthError):
    raise HTTPException(status_code=error.status, detail=str(error)) from error


def _set_session_cookie(response: Response, token: str, expires: datetime):
    response.set_cookie(
        auth.COOKIE_NAME,
        token,
        httponly=True,
        samesite="lax",
        secure=False,  # Local HTTP compatibility. A future remote deployment must require TLS.
        expires=expires,
        path="/",
    )


def _authorize_profile_write(request: Request, profile_id: str):
    try:
        return auth.require_profile_write(
            app.state.feed.db_path, profile_id, request.cookies.get(auth.COOKIE_NAME)
        )
    except auth.AuthError as error:
        _auth_error(error)


def _authorize_book_write(request: Request, book):
    try:
        return auth.require_book_write(app.state.feed.db_path, str(book), request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        _auth_error(error)


def _authorize_run_write(request: Request, run_id):
    try:
        return auth.require_run_write(app.state.feed.db_path, str(run_id), request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        _auth_error(error)


def _authorize_snapshot(request: Request, snapshot_id):
    try:
        return auth.require_snapshot_access(app.state.feed.db_path, snapshot_id, request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        _auth_error(error)


def _authorize_decision(request: Request, decision_id):
    try:
        return auth.require_decision_access(app.state.feed.db_path, decision_id, request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        _auth_error(error)


@app.post("/api/auth/sign-up", status_code=201)
def sign_up_account(settings: auth.SignUp, response: Response):
    try:
        account = auth.create_account(app.state.feed.db_path, settings)
        token, expires = auth.create_session(app.state.feed.db_path, account["id"])
    except auth.AuthError as error:
        _auth_error(error)
    _set_session_cookie(response, token, expires)
    return {"account": account, "preferences": auth.load_preferences(app.state.feed.db_path, account["id"])}


@app.post("/api/auth/sign-in")
def sign_in_account(settings: auth.SignIn, request: Request, response: Response):
    client = request.client.host if request.client else "local"
    try:
        account = auth.sign_in(app.state.feed.db_path, settings, client, time.monotonic())
        token, expires = auth.create_session(app.state.feed.db_path, account["id"])
    except auth.AuthError as error:
        _auth_error(error)
    _set_session_cookie(response, token, expires)
    return {"account": account, "preferences": auth.load_preferences(app.state.feed.db_path, account["id"])}


@app.post("/api/auth/sign-out", status_code=204)
def sign_out_account(request: Request):
    require_local_dashboard(request)
    auth.sign_out(app.state.feed.db_path, request.cookies.get(auth.COOKIE_NAME))
    response = Response(status_code=204)
    response.delete_cookie(auth.COOKIE_NAME, path="/", httponly=True, samesite="lax")
    return response


@app.get("/api/auth/current")
def current_account(request: Request):
    account = auth.account_for_token(app.state.feed.db_path, request.cookies.get(auth.COOKIE_NAME))
    preferences = auth.load_preferences(app.state.feed.db_path, account["id"]) if account else None
    return {"account": account, "preferences": preferences}


@app.get("/api/profiles/{profile_id}/preferences")
def account_preferences(profile_id: UUID, request: Request):
    _authorize_profile_write(request, str(profile_id))
    return auth.load_preferences(app.state.feed.db_path, str(profile_id))


@app.put("/api/profiles/{profile_id}/preferences")
def update_account_preferences(profile_id: UUID, preferences: auth.Preferences, request: Request):
    _authorize_profile_write(request, str(profile_id))
    try:
        return auth.save_preferences(app.state.feed.db_path, str(profile_id), preferences)
    except auth.AuthError as error:
        _auth_error(error)


@app.get("/api/profiles/{profile_id}/positions")
def all_profile_positions(profile_id: UUID, request: Request):
    _authorize_profile_write(request, str(profile_id))
    try:
        return profile_positions(app.state.feed.db_path, str(profile_id))
    except LookupError as error:
        raise HTTPException(404, str(error)) from error


class RiskChange(BaseModel):
    level: Literal["conservative", "balanced", "aggressive"]


@app.patch("/api/profiles/{profile_id}/portfolios/{book}/risk")
def change_risk(profile_id: UUID, book: UUID | Literal["live"], change: RiskChange, request: Request):
    from .paper import transaction
    from .risk import risk_level
    require_local_dashboard(request)
    _authorize_profile_write(request, str(profile_id))
    with transaction(app.state.feed.db_path) as db:
        if not db.execute("SELECT 1 FROM paper_portfolios WHERE profile_id=? AND id=?",
                          (str(profile_id),str(book))).fetchone():
            raise HTTPException(404,"Portfolio not found.")
        return {"level":risk_level(db,str(book),change.level)}


@app.post("/api/profiles/{profile_id}/presence")
def profile_heartbeat(profile_id: UUID, request: Request):
    require_local_dashboard(request)
    _authorize_profile_write(request, str(profile_id))
    try:
        return presence.record_presence(app.state.feed.db_path, str(profile_id))
    except LookupError as error:
        raise HTTPException(404, str(error)) from error


@app.post("/api/profiles/{profile_id}/presence/dismiss")
def dismiss_welcome_back(profile_id: UUID, request: Request):
    require_local_dashboard(request)
    _authorize_profile_write(request, str(profile_id))
    try:
        return presence.dismiss_welcome(app.state.feed.db_path, str(profile_id))
    except LookupError as error:
        raise HTTPException(404, str(error)) from error


@app.get("/api/profiles/{profile_id}/welcome-back")
def read_welcome_back(profile_id: UUID, request: Request, threshold_minutes: int = presence.DEFAULT_THRESHOLD_MINUTES):
    _authorize_profile_write(request, str(profile_id))
    try:
        return presence.welcome_back(app.state.feed.db_path, str(profile_id), threshold_minutes)
    except LookupError as error:
        raise HTTPException(404, str(error)) from error


@app.post("/api/profiles", status_code=201)
def add_profile(settings: ProfileSettings):
    return create_profile(app.state.feed.db_path, settings)


@app.patch("/api/profiles/{profile_id}")
def edit_profile(profile_id: UUID, settings: ProfileSettings, request: Request):
    _authorize_profile_write(request, str(profile_id))
    try:
        return update_profile(app.state.feed.db_path, str(profile_id), settings)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/api/profiles/{profile_id}/portfolios", status_code=201)
def add_portfolio(profile_id: UUID, settings: PortfolioCreate, request: Request):
    _authorize_profile_write(request, str(profile_id))
    try:
        return create_portfolio(app.state.feed.db_path, str(profile_id), settings, starting_cash=settings.starting_cash)
    except (ValueError, csv.Error) as error:
        raise HTTPException(422, str(error)) from error
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/api/profiles/{profile_id}/portfolios/{book}/contributions")
def fund_portfolio(profile_id: UUID, book: UUID | Literal["live"], contribution: Contribution, request: Request):
    require_local_dashboard(request)
    _authorize_profile_write(request, str(profile_id))
    try:
        add_contribution(app.state.feed.db_path, str(profile_id), str(book), contribution)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {"id": str(book)}


@app.delete("/api/profiles/{profile_id}/portfolios/{book}")
def remove_portfolio(profile_id: UUID, book: UUID | Literal["live"], request: Request):
    require_local_dashboard(request)
    _authorize_profile_write(request, str(profile_id))
    try:
        return delete_portfolio(app.state.feed.db_path, str(profile_id), str(book))
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


@app.patch("/api/profiles/{profile_id}/portfolios/{book}")
def edit_portfolio(profile_id: UUID, book: UUID | Literal["live"], settings: PortfolioSettings, request: Request):
    _authorize_profile_write(request, str(profile_id))
    try:
        return update_portfolio(app.state.feed.db_path, str(profile_id), str(book), settings)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.get("/api/paper")
async def paper_account(request: Request, book: UUID | Literal["live"] = LIVE_BOOK, symbol: str = SYMBOL,
                        watch_quote: bool = False):
    await asyncio.to_thread(_authorize_book_write, request, book)
    ticker = symbol.upper()
    if watch_quote and re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,15}", ticker):
        app.state.order_views[ticker] = asyncio.get_running_loop().time() + 12
    return await asyncio.to_thread(paper_state, app.state.feed.db_path, str(book), ticker)


@app.get("/api/paper/closed")
def paper_closed_positions(
    request: Request,
    book: UUID | Literal["live"] = LIVE_BOOK,
    period: Literal["daily", "weekly", "monthly", "all"] = "daily",
):
    _authorize_book_write(request, book)
    return closed_positions(app.state.feed.db_path, str(book), period)


@app.post("/api/paper/orders")
def submit_paper_order(order: PaperOrderRequest, request: Request):
    _authorize_book_write(request, order.book)
    if order.cursor is None and not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,15}", order.symbol.upper()):
        raise HTTPException(status_code=422, detail="Enter one US stock ticker.")
    if order.book == LIVE_BOOK and order.cursor is not None:
        raise HTTPException(status_code=422, detail="Live orders cannot use replay observations.")
    try:
        return execute_action(app.state.feed.db_path, str(order.book), order.symbol.upper(),
                              order.action, str(order.request_id), order.quantity, order.cursor, order.quote_id,
                              order.order_type, order.trigger_price, order.hours, order.keep_automation)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


from .paper_order_routes import ExpectedOrder  # noqa: E402


class CancelOrder(BaseModel):
    book: UUID | Literal["live"]
    expected: ExpectedOrder | None = None      # the order as the user confirmed it; a changed order is refused


@app.post("/api/paper/orders/{order_id}/cancel")
def cancel_paper_order(order_id: int, selection: CancelOrder, request: Request):
    _authorize_book_write(request, selection.book)
    try:
        return cancel_manual(app.state.feed.db_path, str(selection.book), order_id,
                             selection.expected.model_dump() if selection.expected else None)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


class PausedFill(BaseModel):
    book: UUID
    symbol: str
    cursor: Annotated[int, Field(ge=1, le=2**63 - 1)]


@app.post("/api/paper/orders/{order_id}/fill")
def fill_at_cursor(order_id: int, selection: PausedFill, request: Request):
    _authorize_book_write(request, selection.book)
    try:
        return fill_paused_order(app.state.feed.db_path, str(selection.book), selection.symbol,
                                 order_id, selection.cursor)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.get("/api/status")
def service_status():
    feed = app.state.feed
    return {**coverage(feed.db_path, getattr(feed, "symbol", SYMBOL)), "snapshot": feed.status, "history": dict(feed.bars),
            "quote_provider": getattr(feed, "provider", None), "stream_venue": getattr(app.state, "stream_venue", None),
            "quote_fallback_reason": getattr(feed, "fallback_reason", None), "data_source": data_source.get_resolver().status(),
            "checked_at": datetime.now(UTC).isoformat()}


@app.post("/api/decision-snapshots", status_code=201)
def freeze_decision_snapshot(selection: SnapshotRequest, request: Request):
    _authorize_book_write(request, selection.replay.book if selection.replay and selection.replay.book
                          else selection.book)
    try:
        return create_snapshot(app.state.feed.db_path, selection, app.state.source_label)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.get("/api/news")
async def market_news(
    symbol: Annotated[str | None, Query(pattern=r"^[A-Za-z][A-Za-z0-9.\-]{0,15}$")] = None,
    limit: Annotated[int, Query(ge=1, le=20)] = 8,
):
    """Massive news on the pooled async client. A missing key or outage is a status, never an HTTP error."""
    try:
        result = await news.fetch_news(symbol, limit=limit)
    except Exception:
        result = {"status": "error", "scope": "ticker" if symbol else "market",
                  "ticker": symbol.upper() if symbol else None, "items": [], "error": "unavailable",
                  "fetched_at": datetime.now(UTC).isoformat()}
    if result.get("status") == "unconfigured":
        result = dict(result, status="unavailable", items=[])
    return result


# --------------------------------------------------------------------------- Wave 7 recommendations

def _recommend_db():
    return app.state.feed.db_path


@app.get("/api/horizons")
def horizon_catalog():
    return horizons.horizon_catalog()


@app.get("/api/recommendations")
def read_recommendations(
    horizon: Annotated[str, Query(min_length=1, max_length=16)] = "intraday",
    symbol: Annotated[str | None, Query(max_length=16)] = None,
):
    """Stored walk-forward scorecards re-scored against the current pass bar and tax rate (bounded, indexed)."""
    try:
        return recommend.load_recommendations(_recommend_db(), horizon, symbol)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None


@app.get("/api/strategy-gate")
def read_strategy_gate():
    gate, tax_rate = recommend.get_gate(_recommend_db())
    return recommend.gate_settings_payload(gate, tax_rate)


@app.put("/api/strategy-gate")
def write_strategy_gate(request: Request, body: Annotated[dict, Body()]):
    require_local_dashboard(request)
    try:
        return recommend.set_gate(_recommend_db(), body)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None


@app.post("/api/recommendations/refresh", status_code=202)
async def refresh_recommendations(request: Request, body: Annotated[dict | None, Body()] = None):
    """Start a background sweep (cached history only unless {"fetch": true}); one refresh runs at a time."""
    require_local_dashboard(request)
    try:
        selection = recommend.parse_refresh(body)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None
    job, reused = recommend.REFRESH.start(_recommend_db(), selection)
    return {"job_id": job["job_id"], "status": job["status"], "reused": reused,
            "horizons": job["horizons"], "symbols": job["symbols"], "fetch": job["fetch"]}


@app.get("/api/recommendations/jobs/{job_id}")
def read_recommendation_job(job_id: Annotated[str, Path_(max_length=64)]):
    job = recommend.REFRESH.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown or expired refresh job.")
    return job


@app.get("/api/automation/options")
def automation_options():
    from . import recommend, universe
    payload = strategy_options()
    try:
        payload["scorecard_coverage"] = recommend.scorecard_coverage(app.state.feed.db_path, universe.CURATED_SYMBOLS)
    except Exception:
        payload["scorecard_coverage"] = {}
    return payload


@app.post("/api/paper/automation/start", status_code=201)
def start_paper_automation(settings: AutomationStart, request: Request):
    _authorize_book_write(request, settings.book)
    try:
        return start_automation(app.state.feed.db_path, settings)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.get("/api/paper/automation/settings/{book}")
def previous_settings(book: UUID | Literal["live"], request: Request):
    from . import paper_automation, run_handoff
    _authorize_book_write(request, book)
    with paper_automation._reader(app.state.feed.db_path) as reader:
        return run_handoff.settings(reader, str(book))


@app.get("/api/paper/automation/active/{book}")
def read_active_automation(book: UUID | Literal["live"], request: Request):
    """The enabled live run for a portfolio (or null), so a reloaded page can observe and stop it."""
    _authorize_book_write(request, book)
    return active_run(app.state.feed.db_path, str(book))


@app.get("/api/paper/automation/{run_id}")
def read_paper_automation(run_id: UUID, request: Request):
    _authorize_run_write(request, run_id)
    try:
        return automation_state(app.state.feed.db_path, str(run_id))
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/api/paper/automation/{run_id}/stop")
def stop_paper_automation(run_id: UUID, request: Request):
    _authorize_run_write(request, run_id)
    try:
        return stop_automation(app.state.feed.db_path, str(run_id))
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


def _replay_run_only(request: Request, run_id):
    """Prompt 87 (G2/G23): the browser-stepped candle routes serve Replay only; live runs are server-driven."""
    _authorize_run_write(request, run_id)
    with closing(sqlite3.connect(app.state.feed.db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        row = connection.execute("SELECT replay_start FROM paper_automation_runs WHERE id=?", (str(run_id),)).fetchone()
    if row is not None and row[0] is None:
        raise HTTPException(409, "Live automation runs are driven by the server engine; this route serves Replay only.")


@app.post("/api/paper/automation/{run_id}/candles")
def prepare_paper_candle(run_id: UUID, selection: SnapshotRequest, http: Request):
    _replay_run_only(http, run_id)
    try:
        return claim_candle(app.state.feed.db_path, str(run_id), selection, app.state.source_label)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.post("/api/paper/automation/{run_id}/jobs/{job_id}/analyze")
def analyze_paper_candle(run_id: UUID, job_id: UUID, request: AutomationAnalysis, http: Request):
    _replay_run_only(http, run_id)
    try:
        return analyze_candle(app.state.feed.db_path, str(run_id), str(job_id), request, request_decision)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.get("/api/decision-snapshots/{snapshot_id}")
def read_decision_snapshot(snapshot_id: UUID, request: Request):
    _authorize_snapshot(request, snapshot_id)
    snapshot = get_snapshot(app.state.feed.db_path, str(snapshot_id))
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Decision snapshot not found.")
    return snapshot


@app.post("/api/decisions", status_code=201)
def decide(http: Request, request: DecisionRequest | None = None):
    snapshot_id = str(request.snapshot_id) if request and request.snapshot_id else None
    if snapshot_id:
        _authorize_snapshot(http, snapshot_id)
    return request_decision(app.state.feed.db_path, snapshot_id, image_url=request.image_url if request else None)


@app.get("/api/decisions/{decision_id}")
def read_decision(decision_id: UUID, request: Request):
    _authorize_decision(request, decision_id)
    decision = get_decision(app.state.feed.db_path, str(decision_id))
    if decision is None:
        raise HTTPException(status_code=404, detail="Decision not found.")
    return decision


@app.get("/api/decisions/{decision_id}/capture")
def read_decision_capture(decision_id: UUID, request: Request):
    _authorize_decision(request, decision_id)
    png = get_capture(app.state.feed.db_path, str(decision_id))
    if png is None:
        raise HTTPException(status_code=404, detail="Chart capture not found.")
    return Response(png, media_type="image/png", headers={"X-Content-Type-Options": "nosniff"})


@app.get("/api/decisions/{decision_id}/voice-summary")
def read_voice_summary(decision_id: UUID, request: Request):
    _authorize_decision(request, decision_id)
    summary = decision_voice_summary(app.state.feed.db_path, str(decision_id))
    if summary is None:
        raise HTTPException(status_code=404, detail="Decision not found.")
    return summary


LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")
BROWSER_FETCH_HEADERS = ("sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest")


def _loopback_url(value: str, *, origin: bool) -> bool:
    """http(s) URL on a loopback host (any port) with no userinfo. An Origin must also carry no path, query or
    fragment (a Referer naturally has a path)."""
    try:
        parsed = urlsplit(value)
        parsed.port   # raises ValueError for a malformed port
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or parsed.hostname not in LOOPBACK_HOSTS:
        return False
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return False
    return not (origin and (parsed.path or parsed.query or parsed.fragment or value.endswith(("?", "#"))))


def _loopback_host(host: str) -> bool:
    return bool(host) and "@" not in host and "/" not in host and _loopback_url(f"http://{host}", origin=True)


def require_local_dashboard(request: Request):
    """Reject requests that a non-local web page could make (cross-site requests and DNS rebinding).

    - Origin, when present, must be a bare loopback origin (no userinfo, path, query or fragment).
    - Without Origin, a Referer, when present, must be a loopback URL. Without both, the browser must not say that
      another site asked (Sec-Fetch-Site).
    - A browser-made request (one carrying Origin, Referer or Sec-Fetch-* headers) must also name a loopback Host
      (any port: the Vite dev proxy forwards the original localhost:5175 Host). Non-browser local clients that send
      none of those headers are not a cross-site vector and keep working.
    """
    headers = request.headers
    origin, referer = headers.get("origin"), headers.get("referer")
    allowed = True
    if origin is not None:
        allowed = _loopback_url(origin, origin=True)
    elif referer is not None:
        allowed = _loopback_url(referer, origin=False)
    elif headers.get("sec-fetch-site") in ("cross-site", "same-site"):
        allowed = False     # a link or form on another page that hides where it came from
    browser = origin is not None or referer is not None or any(h in headers for h in BROWSER_FETCH_HEADERS)
    if allowed and browser:
        allowed = _loopback_host(headers.get("host") or "")
    if not allowed:
        raise HTTPException(status_code=403, detail="Use the local dashboard.")


@app.websocket("/api/chat/voice")
async def chart_voice(socket: WebSocket):
    from .gemini_voice import relay
    try:
        if not socket.headers.get("origin"):
            raise HTTPException(403)
        require_local_dashboard(socket)
    except HTTPException:
        await socket.close(1008)
        return
    await relay(socket, app.state.feed.db_path)


@app.post("/api/status/webull-paper")
def paper_access(request: Request, response: Response):
    require_local_dashboard(request)
    response.headers["Cache-Control"] = "no-store"
    return check_paper(SYMBOL)


@app.post("/api/chart-agent")
async def ask_chart_agent(question: ChartAgentRequest, request: Request, response: Response):
    require_local_dashboard(request)
    if question.profile_id is not None:
        await asyncio.to_thread(_authorize_profile_write, request, str(question.profile_id))
    if question.book is not None:
        await asyncio.to_thread(_authorize_book_write, request, question.book)
    if question.chart is not None:
        frozen = await asyncio.to_thread(get_snapshot, app.state.feed.db_path, str(question.chart.snapshot_id))
        book = ((frozen or {}).get("facts", {}).get("account") or {}).get("book")
        if book:
            await asyncio.to_thread(_authorize_book_write, request, book)
    response.headers["Cache-Control"] = "no-store"
    return await run_chart_agent(app.state.feed.db_path, question)


@app.post("/api/decisions/{decision_id}/chat")
def discuss(decision_id: UUID, question: Question, request: Request, response: Response):
    require_local_dashboard(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        return ask_chat(read_voice_summary(decision_id, request), question)
    except ChatError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error


@app.post("/api/voice/sessions", status_code=201)
def start_voice_session(offer: VoiceRequest, request: Request, response: Response):
    require_local_dashboard(request)
    summary = read_voice_summary(offer.decision_id, request)
    try:
        result = exchange_voice_offer(summary, offer.sdp)
    except VoiceConnectionError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error
    response.headers["Cache-Control"] = "no-store"
    return result


@app.websocket("/api/candles/live")
async def live_candles(socket: WebSocket, symbol: Symbol = SYMBOL, interval: Interval = "1m", session: Session = "RTH",
                       paper: bool = False, refresh: int = Query(0, ge=0, le=15)):
    await socket.accept()
    symbol = symbol.upper()
    feed = chart_feed(socket.app, symbol, paper)
    state = socket.app.state
    key = (symbol, paper)
    if symbol != SYMBOL and key not in state.chart_feeds:
        task = asyncio.create_task(feed.run_bars(paper=paper)) if state.live_enabled else None
        state.chart_feeds[key] = (feed, task)
    if refresh and not paper:
        feed.refresh_rates[id(socket)] = refresh
    refresh = refresh or 1
    feed.viewers += 1
    feed.viewed.set()
    previous = None
    last_status = None
    revision = None
    revision_reader = None
    try:
        revision_reader = _open_data_version_reader(feed.db_path)
        while True:
            # Rebuild only on writes or a minute boundary. A session can contain thousands of bars.
            revision, stale = await asyncio.to_thread(_chart_revision, revision_reader, symbol, revision)
            if stale:
                minutes, source_time, as_of = await asyncio.to_thread(chart_minutes, feed.db_path, symbol, session)
                latest_minute = minutes[-1]["candle"]["timestamp"] if minutes else None
                scheduled = market_session(as_of)
                rows = await asyncio.to_thread(aggregate_candles, minutes, interval, as_of)
                current = {row["candle"]["timestamp"]: row for row in rows}
            else:
                current = previous
            metadata = (feed.status, source_time, tuple(feed.bars.items()), latest_minute, scheduled)
            initial = previous is None
            updated = rows if initial else [row for key, row in current.items() if previous.get(key) != row]
            removed = [] if initial else sorted(previous.keys() - current.keys())
            if initial or updated or removed or metadata != last_status:
                await socket.send_json({
                    "type": "snapshot" if initial else "update",
                    "symbol": symbol, "interval": interval, "source": "Webull PaperTrade" if paper else socket.app.state.source_label,
                    "feed_status": metadata[0], "latest_source_ms": metadata[1],
                    "latest_minute": latest_minute, "scheduled_session": scheduled,
                    "session": session, "bars_status": feed.bars,
                    "candles": updated, "removed": removed,
                })
            previous, last_status = current, metadata
            try:
                incoming = await asyncio.wait_for(socket.receive(), timeout=refresh)
            except TimeoutError:
                continue
            if incoming["type"] == "websocket.disconnect":
                break
    except WebSocketDisconnect:
        pass
    finally:
        if revision_reader is not None:
            revision_reader.close()
        feed.refresh_rates.pop(id(socket), None)
        feed.viewers -= 1
        if symbol != SYMBOL and not feed.viewers:
            _, task = state.chart_feeds.pop(key)
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
