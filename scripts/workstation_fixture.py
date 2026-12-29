"""Offline market recording and Decisions transport for the workstation SmokeTest."""

from collections import Counter
from contextlib import asynccontextmanager, closing
import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
from struct import unpack
import sys
from typing import Literal
from unittest.mock import patch
from urllib.error import HTTPError
from uuid import UUID

import uvicorn

from backend import analyzer_routes
from backend.chart_capture import decode_capture
from backend.chart_agent import run_chart_agent
from backend.live_feed import SYMBOL as LIVE_SYMBOL
from backend.main import app
from backend.observations import initialize_database, record_observation
from backend.paper import LIVE_BOOK, process_live_account
from backend.paper_automation import start_automation as real_start_automation
from backend.timeframes import EASTERN
from backend.webull import WebullError
from scripts.check_prompt9 import at, save
from scripts.check_chart_agent import ScriptedModel
from scripts.check_options import delayed_browser_chain as browser_chain
from scripts import workstation_compare
from scripts.workstation_wave78 import (
    AnalyzerFixture,
    check_wave78_sqlite,
    SelectionFixture,
    fixture_news,
    read_strategy_gate_row,
    regular_session_clock,
    seed_scorecards,
)

SYMBOL = "SMOKE"
EVENTS = [
    ("14:30:05", 80), ("14:31:05", 70), ("14:32:05", 60), ("14:33:05", 75),
    ("14:34:05", 100), ("14:35:05", 100), ("14:35:15", 100), ("14:36:05", 80),
    ("14:37:05", 70), ("14:37:15", 110), ("14:37:25", 70), ("14:38:05", 120),
    ("14:39:05", 100), ("14:40:05", 75), ("14:41:05", 105), ("14:41:15", 105),
    ("14:42:05", 130), ("14:43:05", 110),
]
BUY_FILL = 6
ACTIONS = {"14:34": "buy", "14:36": "sell", "14:38": "buy", "14:40": "close", "14:41": "wait"}
CROSSES = {"14:34": "up", "14:36": "down", "14:38": "up", "14:40": "down"}
VETO = "reject_unsupported_signal"


def _closed_history_timestamps(now_utc):
    """Six ascending times for today's closed orders: the last 12 minutes, cut at Eastern midnight."""
    midnight = datetime.combine(now_utc.astimezone(EASTERN).date(), datetime.min.time(), EASTERN).astimezone(UTC)
    start = max(midnight, now_utc - timedelta(minutes=12))
    return [start + (now_utc - start) * index / 6 for index in range(6)]


def record(database, index):
    time, price = EVENTS[index]
    return save(database, SYMBOL, time, price, 1000 + index * 25)


def read_database(database):
    return sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)


def serve(port, database):
    assert os.environ["INVEST_LIVE_FEED"] == "0" and not database.exists()
    initialize_database(database)
    for index in range(len(EVENTS)):
        row_id = record(database, index)
        assert row_id == index + 1
    workstation_compare.seed_prices(database)
    calls = []
    agent_snapshots = set()
    automation_starts = []
    smoke_extra = {}
    from backend import standing
    lifecycle_state = standing.lifecycle_state

    def fixture_lifecycle(run, now=None):
        return lifecycle_state(run, smoke_extra.get("automation_clock") or now)
    analyzer_now = regular_session_clock()
    analyzer_fixture = AnalyzerFixture(clock=lambda: analyzer_now)
    selection_fixture = SelectionFixture()

    def tracked_start_automation(db_path, settings):
        automation_starts.append({
            "symbol": settings.symbol,
            "symbols": list(settings.symbols),
            "mode": settings.mode,
            "strategy": settings.strategy,
            "interval": settings.interval,
            "horizon": settings.horizon,
            "horizon_mode": settings.horizon_mode,
            "automation_mode": settings.automation_mode,
            "legacy_mode": settings.legacy_mode,
            "multi_day_options_sleeve": settings.multi_day_options_sleeve,
            "allow_overnight": settings.allow_overnight,
            "option_expiry_cutoff": settings.option_expiry_cutoff,
            "universe": dict(settings.universe) if isinstance(settings.universe, dict) else settings.universe,
            "gate_acknowledged": settings.gate_acknowledged,
            "selection": settings.selection,
            "ai_review": settings.ai_review,
            "confirmed": dict(settings.confirmed or {}),
        })
        return real_start_automation(db_path, settings)

    async def chart_agent_fixture(database, question):
        if question.question == "Should I wait?":
            replies = [("text", "Do you want the WAIT rule or an assessment of the current chart?")]
        elif question.question == "Format check":
            # Prompt 79: the chat renders a safe Markdown subset; raw HTML in a reply must stay inert text.
            replies = [("text", "**Rules** apply:\n- $SPY chart\n- `WAIT` stays flat\n\n"
                                "<script>window.__bullwardXss = 1</script>")]
        elif question.question.startswith(("Assess", "Run the decision", "Run a new decision")):
            if question.chart:
                agent_snapshots.add(str(question.chart.snapshot_id))
            if "slowly" in question.question:
                await asyncio.sleep(2)
            tool_action = "compare" if "compare" in question.question else "tool"
            replies = [(tool_action, "assess_current_chart"), ("text", "Assessment complete.")]
        else:
            if "pause first" in question.question:
                await asyncio.sleep(3)   # Prompt 79: long enough for the browser check to press Cancel
            replies = [("tool", "read_decision_rules"), ("text", "WAIT means stay flat in the paper account.")]
        return await run_chart_agent(database, question, model=ScriptedModel(*replies))

    @app.post("/api/workstation-smoke/chart-bars")
    def chart_bars():
        from backend.market_bars import store_bars
        rows = [dict(time=f"2026-11-09T{hour}:{minute:02}:00Z", trading_session=session,
                     open=90, high=120, low=80, close=100 + minute, volume=500)
                for session, hour in [("OVN", "03"), ("PRE", "10"), ("RTH", "15"), ("ATH", "22")]
                for minute in range(5)]
        return store_bars(database, LIVE_SYMBOL, rows, "Controlled fixture")

    @app.post("/api/workstation-smoke/analyzer-bars")
    def analyzer_bars():
        """Thirty saved regular-hours minutes of AAPL, so the Analyzer's plan chart has candles to draw (Prompt 95 review)."""
        from backend.market_bars import store_bars
        start = datetime(2026, 11, 18, 14, 30, tzinfo=UTC)
        rows = [dict(time=(start + timedelta(minutes=minute)).isoformat(), trading_session="RTH",
                     open=150, high=153, low=149, close=150 + minute % 3, volume=500) for minute in range(30)]
        return store_bars(database, "AAPL", rows, "Controlled fixture")

    @app.get("/api/workstation-smoke/state")
    def smoke_state():
        with closing(read_database(database)) as connection:
            present = {name for name, in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            counts = {
                key: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] if table in present else 0
                for key, table in [("orders", "paper_orders"), ("fills", "paper_fills"), ("observations", "observations")]
            }
        return {
            **counts,
            "calls": calls,
            "automation_starts": automation_starts,
            "analyzer_calls": analyzer_fixture.calls,
            "selection_calls": selection_fixture.calls,
            "gate_db_custom": smoke_extra.get("gate_db_custom"),
        }

    @app.post("/api/workstation-smoke/seed-scorecards")
    def smoke_seed_scorecards():
        return seed_scorecards(database)

    @app.post("/api/workstation-smoke/standing")
    def smoke_standing(profile: UUID):
        from backend.paper import transaction
        from backend.paper_automation import AutomationStart
        from backend.workspace import PortfolioSettings, create_portfolio
        books = [create_portfolio(database, str(profile), PortfolioSettings(name=name))["id"]
                 for name in ("Standing A", "Standing B")]
        runs = [real_start_automation(database, AutomationStart(symbol="SPY", mode="sma", book=book))["run"]["id"]
                for book in books]
        with transaction(database) as connection:
            for day, net in (("2026-12-17", 6), ("2026-12-18", 12)):
                metrics = {"net_pnl": net, "return_pct": net / 10, "spy_return_pct": .5, "trades": 2,
                           "gross_loss": 2, "gross_profit": net + 2, "r_sum": 1, "r_trades": 2,
                           "max_drawdown": .01, "win_rate": .5, "switches": []}
                connection.execute("INSERT INTO standing_run_days VALUES (?,?,?,?,?,1,?)",
                                   (runs[0], day, day + "T14:30:00+00:00", day + "T21:00:00+00:00",
                                    day + "T14:15:00+00:00", json.dumps(metrics)))
        return {"books": books, "runs": runs}

    @app.post("/api/workstation-smoke/performance")
    def smoke_performance(run: UUID):
        """Prompt 96: three closed DIA trades of a standing run with their journals, saved minutes around them, the
        session's AI review and skipped entry checks. Net +$35 on 3 trades, profit factor 4.5."""
        from backend.market_bars import store_bars
        from backend.paper import stamp, transaction
        start = datetime(2026, 12, 18, 14, 30, tzinfo=UTC)
        store_bars(database, "DIA", [dict(time=(start + timedelta(minutes=minute)).isoformat(), trading_session="RTH",
                                          open=100, high=104, low=98, close=100 + minute % 3, volume=500)
                                     for minute in range(60)], "Controlled fixture")
        trades = [("orb", 1, 11, "100", "103", {"entry_mid": 99.95, "low": 98.5, "high": 104}, "take_profit"),
                  ("vwap-reclaim", 15, 25, "101", "100", {"entry_mid": 101, "low": 99.5, "high": 101.5}, "stop_loss"),
                  ("orb", 30, 40, "100.5", "102", {"entry_mid": 100.5, "low": 100, "high": 102.5}, "max_hold")]
        with transaction(database) as connection:
            book = connection.execute("SELECT book FROM paper_automation_runs WHERE id=?", (str(run),)).fetchone()[0]
            for index, (playbook, opened, closed, entry, exit_price, journal, reason) in enumerate(trades):
                sizing = {"quantity": 10, "max_loss": "20", "journal": {"v": 1, "playbook": playbook, "bars": 10, **journal}}
                connection.execute(
                    """INSERT INTO automation_positions (id, run, book, symbol, code, instrument, venue, quantity, entry_price,
                       exit_plan, sizing, gates, created_at, opened_at, status, exit_reason, exit_price, closed_at, entry_strategy)
                       VALUES (?, ?, ?, 'DIA', 'DIA', 'stock', 'local', 10, ?, ?, ?, '{}', ?, ?, 'closed', ?, ?, ?, ?)""",
                    (f"smoke-performance-{index}", str(run), book, entry,
                     json.dumps({"stop_loss": str(float(entry) - 2), "take_profit": str(float(entry) + 4)}), json.dumps(sizing),
                     stamp(start + timedelta(minutes=opened)), stamp(start + timedelta(minutes=opened)), reason, exit_price,
                     stamp(start + timedelta(minutes=closed)), playbook))
            review = {"status": "ok", "provider": "openai", "model": "fixture", "at": stamp(start + timedelta(hours=7)),
                      "summary": "Both orb trades closed above entry.", "went_well": ["Exits kept most of the move."],
                      "went_wrong": ["The vwap-reclaim entry stopped out."], "lessons": ["Orb entries after 09:30 worked."],
                      "experiments": [{"playbook": "orb", "idea": "Test a later stop."}],
                      "headline": {"text": "Orb carried the day", "provider": "deepseek"}}
            connection.execute("""UPDATE standing_run_days SET metrics=json_set(metrics,'$.review',json(?))
                                  WHERE run=? AND session='2026-12-18'""", (json.dumps(review), str(run)))
            for minute, reason in ((5, "Spread 0.42% above cap"), (6, "Spread 0.51% above cap"), (7, "Outside the entry window")):
                moment = stamp(start + timedelta(minutes=minute))
                connection.execute("""INSERT INTO paper_automation_jobs (id, run_id, book, symbol, interval, strategy, candle,
                                      cutoff, status, reason, settings_version) VALUES (?, ?, ?, 'DIA', '1m', 'smoke', ?, ?,
                                      'no_order', ?, 1)""", (f"smoke-refusal-{minute}", str(run), book, moment, moment, reason))
        return {"run": str(run), "net_pnl": 35.0, "trades": 3}

    @app.post("/api/workstation-smoke/automation-clock/{phase}")
    def automation_clock(phase: Literal["open", "weekend", "reset"]):
        smoke_extra["automation_clock"] = {
            "open": datetime(2026, 12, 18, 16, tzinfo=UTC),
            "weekend": datetime(2026, 12, 19, 16, tzinfo=UTC),
            "reset": None,
        }[phase]
        return {"phase": phase}

    @app.get("/api/workstation-smoke/strategy-gate-db")
    def smoke_strategy_gate_db():
        row = read_strategy_gate_row(database)
        if (
            row.get("present")
            and abs(row["pass_bar"].get("min_profit_factor", 0) - 1.6) < 1e-9
            and abs((row.get("tax_rate") or 0) - 0.25) < 1e-9
        ):
            smoke_extra["gate_db_custom"] = row
        return row

    @app.get("/api/workstation-smoke/analyzer-config")
    def smoke_analyzer_config():
        return analyzer_fixture.config()

    @app.post("/api/workstation-smoke/analyzer-mode/{mode}")
    def smoke_analyzer_mode(mode: Literal["normal", "gate_fail", "missing_history"]):
        return analyzer_fixture.set_mode(mode)

    @app.post("/api/workstation-smoke/long-chart")
    def long_chart():
        from backend.market_bars import store_bars
        rows = []
        for day in range(16, 21):
            start = datetime(2026, 11, day, 14, 30, tzinfo=UTC)
            for minute in range(390):
                time = start + timedelta(minutes=minute)
                price = 100 + minute % 20
                rows.append(dict(time=time.isoformat(), trading_session="RTH",
                                 open=price, high=price + 1, low=price, close=price + 1, volume=500))
        return store_bars(database, LIVE_SYMBOL, rows, "Controlled fixture")

    def chart_minutes(ticker, session, *, paper=False):
        if ticker != "MSFT" or session != "RTH":
            raise WebullError("empty")
        return [dict(time="2026-11-09T15:00:00Z", trading_session=session,
                     open=240, high=260, low=230, close=250, volume=500)]

    lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def chart_fixture_lifespan(application):
        async with lifespan(application):
            application.state.live_enabled = True
            yield

    app.router.lifespan_context = chart_fixture_lifespan

    @app.post("/api/workstation-smoke/duplicate")
    def duplicate_buy_fill():
        return {"row_id": record(database, BUY_FILL)}

    @app.post("/api/workstation-smoke/scanner")
    async def seed_scanner(profile: UUID | None = None):
        from backend import ai_router, quick_scanner
        from backend.history import upsert_bars
        from backend.workspace import DEFAULT_PROFILE_ID

        start = datetime(2026, 12, 17, 14, 30, tzinfo=UTC)
        rows = []
        for day in range(2):
            for minute in range(0, 50, 5):
                moment = start + timedelta(days=day, minutes=minute)
                price = 100 if day == 0 else 102 + minute / 10
                rows.append(dict(symbol="SPY", interval="5m", ts_ms=int(moment.timestamp()*1000),
                                 source="schwab", open=price, high=price+1, low=price-1, close=price+0.5,
                                 volume=1000 if day == 0 else 3500, session="regular", adjusted=True))
        upsert_bars(database, rows)
        output = quick_scanner.Labels(tickers=[quick_scanner.Label(
            symbol="SPY", attention=0.9, regime="trend", catalyst=False, reason="Volume supports momentum.",
            strategy="sma")])
        owner = str(profile) if profile is not None else DEFAULT_PROFILE_ID
        with patch.object(ai_router, "ask_json", return_value=ai_router.AIResult(output, "deepseek", "fixture", False, None, 0)):
            await quick_scanner.scan(database, owner, manual=True,
                                     now=start + timedelta(days=1, minutes=50))
        return quick_scanner.latest_scan("SPY", db=database, profile=owner)

    @app.post("/api/workstation-smoke/portfolio-price/{stage}")
    def portfolio_price(stage: Literal["fill", "mark"]):
        market_time, price = ("14:44:05", 125) if stage == "fill" else ("14:45:05", 150)
        row_id = record_observation(database, {
            "id": LIVE_SYMBOL, "price": price, "time": int(at(market_time).timestamp() * 1000), "day_volume": 1000,
        }, datetime.now(UTC))
        # The browser checks exact ledger arithmetic ($950 cash after 2 x $125), so this one manual fill is taken
        # without the modeled spread; test_p87_paper_fills covers the friction itself.
        # The recorded trade is always on the same day, whatever the hour of this run, so it counts as one of the regular
        # hours after the order. test_order_hours covers that rule.
        with patch("backend.costs.fill_friction", return_value=0.0), patch("backend.order_hours.may_fill", return_value=True):
            process_live_account(database)
        return {"row_id": row_id}

    @app.post("/api/workstation-smoke/compare/{stage}")
    def compared_portfolio(stage: Literal["add", "import", "remove"]):
        return dict(add=workstation_compare.add_portfolio, remove=workstation_compare.remove_portfolio,
                    **{"import": workstation_compare.import_portfolio})[stage](database)

    @app.post("/api/workstation-smoke/closed-history")
    def seed_closed_history():
        from backend.paper import stamp, transaction
        now_utc = datetime.now(UTC)
        ten_days_ago = now_utc - timedelta(days=10)
        today = _closed_history_timestamps(now_utc)
        with transaction(database) as conn:
            row = conn.execute("SELECT id FROM paper_portfolios WHERE name = 'Imported desk'").fetchone()
            assert row is not None
            book = row["id"]
            obs_id = conn.execute("SELECT id FROM observations ORDER BY id LIMIT 1").fetchone()[0]
            entries = [
                ("AMD", "buy", "buy", 1, "100", ten_days_ago),
                ("AMD", "sell", "sell", 1, "120", ten_days_ago + timedelta(minutes=1)),
                ("TQQQ", "buy", "buy", 1, "40", today[0]),
                ("TQQQ", "sell", "sell", 1, "50", today[1]),
                ("NVDA", "buy", "buy", 1, "100", today[2]),
                ("NVDA", "sell", "sell", 1, "95", today[3]),
                ("QQQ", "buy", "buy", 1, "500", today[4]),
                ("QQQ", "sell", "sell", 1, "500", today[5]),
            ]
            for index, (sym, action, side, qty, fill_price, when) in enumerate(entries):
                ts = stamp(when)
                order_id = conn.execute(
                    """INSERT INTO paper_orders
                       (account_id, request_id, symbol, action, side, requested_quantity, quantity,
                        submitted_at, after_id, status, order_type)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'filled', 'market') RETURNING id""",
                    (book, f"smoke-closed-{index}", sym, action, side, str(qty), qty, ts, obs_id),
                ).fetchone()[0]
                conn.execute("INSERT INTO paper_fills VALUES (?, ?, ?, ?)", (order_id, obs_id, fill_price, ts))
        return {"seeded": len(entries)}

    @app.post("/api/workstation-smoke/live-account")
    def live_account(profile: UUID):
        """A connected Schwab account of this profile. No sign-in is behind it, so nothing can be read or sent."""
        from backend.paper import stamp, transaction
        now, account = stamp(datetime.now(UTC)), "lv_" + "5" * 32
        with transaction(database) as conn:
            conn.execute("""INSERT INTO broker_bindings (provider, token_owner, owned_at, connected_at) VALUES ('schwab', ?, ?, ?)
                            ON CONFLICT(provider) DO UPDATE SET token_owner=excluded.token_owner, owned_at=excluded.owned_at,
                            connected_at=excluded.connected_at, disconnected_at=NULL""", (str(profile), now, now))
            conn.execute("""INSERT INTO live_accounts (id, profile, kind, provider, name, fingerprint, mask, account_type, account_class,
                            execution, created_at) VALUES (?, ?, 'broker', 'schwab', 'Smoke Schwab', ?, '••0000', 'margin', 'taxable', 'locked', ?)""",
                         (account, str(profile), "5" * 64, now))
        return {"account": account}

    @app.post("/api/workstation-smoke/stale-presence")
    def stale_presence():
        """Backdate every profile's last heartbeat two hours so the next page load shows Welcome back."""
        from backend.paper import stamp, transaction
        now_utc = datetime.now(UTC)
        stale = stamp(now_utc - timedelta(hours=2))
        with transaction(database) as conn:
            row = conn.execute(
                """SELECT p.profile_id FROM paper_orders o JOIN paper_portfolios p ON p.id = o.account_id
                   WHERE o.submitted_at >= ? ORDER BY o.submitted_at DESC LIMIT 1""", (stale,)).fetchone()
            assert row is not None, "No recent order to summarize."
            conn.execute(
                """INSERT INTO profile_presence (profile_id, last_seen_at)
                   SELECT id, ? FROM workstation_profiles WHERE true
                   ON CONFLICT(profile_id) DO UPDATE SET last_seen_at = excluded.last_seen_at,
                   last_welcome_dismissed_at = NULL""", (stale,))
        return {"profile": row["profile_id"], "last_seen_at": stale}

    @app.get("/api/workstation-smoke/presence/{profile_id}")
    def smoke_presence(profile_id: str):
        with closing(read_database(database)) as connection:
            row = connection.execute(
                "SELECT last_seen_at, last_welcome_dismissed_at FROM profile_presence WHERE profile_id = ?",
                (profile_id,)).fetchone()
        return {"last_seen_at": row[0], "dismissed_at": row[1]} if row else {}

    def transport(request, timeout):
        assert request.full_url == "https://api.openai.com/v1/decisions" and request.get_method() == "POST"
        assert 0 < timeout <= 20
        payload = json.loads(request.data)
        evidence, image = payload["input"][0]["content"]
        assert evidence["type"] == "input_json" and image["type"] == "input_image"
        facts = evidence["data"]
        assert (facts["symbol"], facts["interval"], facts["market_data"]) == (SYMBOL, "1m", "constructed")
        candle = facts["candle_timestamp"][11:16]
        assert candle in {"14:33", "14:34", "14:35", "14:36", "14:37", "14:38", "14:39", "14:40", "14:41"}
        cutoff = at(f"{candle}:00")
        assert cutoff.date().isoformat() == facts["candle_timestamp"][:10]
        assert (at(facts["decision_time"][11:19]) - cutoff).total_seconds() == 60
        png, tag = decode_capture(image["image_url"])
        assert tag == facts["snapshot_id"] and unpack(">II", png[16:24]) == (960, 440)
        digest = sha256(png).hexdigest()
        review = facts.get("review")
        role = "reviewer" if review else "analyst"
        crossover = CROSSES.get(candle, "none")
        assert (facts["sma"]["crossover"] or "none") == crossover
        action = ACTIONS.get(candle, "hold")
        choices = {"action": action, "crossover": crossover, "evidence": "sufficient"}
        if review:
            assert review["proposal"] == action and review["analyst_answers"] == choices
            assert review["backend_rule_result"] == "passed"
            choices = {"verdict": VETO if candle == "14:38" else "accept"}
        assert [question["name"] for question in payload["questions"]] == list(choices)
        agent = tag in agent_snapshots
        calls.append({"candle": candle, "role": role, "snapshot_id": tag, "sha256": digest, "agent": agent})
        if candle == "14:33" or (agent and candle == "14:40"):
            assert role == "analyst"
            raise HTTPError(request.full_url, 503, "Controlled provider outage", {}, None)
        if not agent and candle == "14:41" and role == "analyst" and sum(
                call["snapshot_id"] == tag and call["role"] == "analyst" for call in calls) == 1:
            error = BytesIO(b'{"error":{"code":"rate_limit_exceeded"}}')
            raise HTTPError(request.full_url, 429, "Controlled rate limit", {"Retry-After": "2"}, error)
        return BytesIO(json.dumps({
            "id": f"smoke-{role}-{digest}",
            "answers": [{"name": name, "type": "choice", "choice": value,
                         **({"probabilities": [{"value": value, "probability": 0.64 if candle == "14:39" else 0.82}]}
                            if agent and name == "action" else {})} for name, value in choices.items()],
        }).encode())

    async def browser_chain_async(*args, **kwargs):
        kwargs.pop("source", None)
        kwargs.pop("client", None)
        return browser_chain(*args, **kwargs)

    analyzer_routes.set_sources(analyzer_fixture.sources())
    try:
        with (patch.dict(os.environ, {
                  "OPENAI_API_KEY": "fixture-only",
                  "DEEPSEEK_API_KEY": "",  # the AI providers panel and router never reach DeepSeek here
                  "SCHWAB_CLIENT_ID": "",
                  "SCHWAB_CLIENT_SECRET": "",
                  "SCHWAB_LIVE_ORDERS": "0",
                  "MASSIVE_API_KEY": "",
              }),
              patch("backend.option_chain.chain", browser_chain),
              patch("backend.option_chain.chain_async", browser_chain_async),
              patch("backend.analyzer.ask_openai", workstation_compare.explain_holdings),
              patch("backend.main.run_chart_agent", chart_agent_fixture),
              patch("backend.main.start_automation", tracked_start_automation),
              patch("backend.news.fetch_news", fixture_news),
              patch("backend.strategy_selection._router_ask", selection_fixture),
              patch("backend.standing.lifecycle_state", fixture_lifecycle),
              patch("backend.decisions.urlopen", transport),
              patch("backend.stocks.read_listings", return_value={
                  "AAPL": "Apple Inc.", "MSFT": "Microsoft Corporation",
                  "GOOG": "Alphabet Inc. - Class C", "GOOGL": "Alphabet Inc. - Class A",
                  "FUND": "Google ecosystem ETF",
              }),
              patch("backend.stocks.logo", return_value=None),
              patch("backend.stocks._market_request", return_value=[
                  dict(symbol="MSFT", price="250", pre_close="200", last_trade_time=1794236400000),
                  dict(symbol="AAPL", price="150", pre_close="125", last_trade_time=1794236400000),
                  dict(symbol="SPY", price="500", pre_close="495", low="490", high="502.50", last_trade_time=1794236400000),
                  dict(symbol="QQQ", price="420", pre_close="415", last_trade_time=1794236400000),
                  dict(symbol="DIA", price="390", pre_close="392", last_trade_time=1794236400000),
                  dict(symbol="USO", price="75", pre_close="74", last_trade_time=1794236400000),
                  dict(symbol="IBIT", price="55", pre_close="52", last_trade_time=1794236400000),
              ]),
              patch("backend.benchmarks.daily_price", return_value=dict(price=100, previous=99, observed_at="2026-11-09",
                  history=[dict(day="2026-11-08",price=99),dict(day="2026-11-09",price=100)])),
              patch("backend.benchmarks.crypto_prices", return_value={
                  "BTCUSD": dict(price=200, previous=205, observed_at="2026-11-09T15:00:00Z"),
              }),
              patch("backend.live_feed.stock_minutes", chart_minutes)):
            uvicorn.run(app, host="127.0.0.1", port=port)
    finally:
        analyzer_routes.set_sources(None)


def check(database, calls, state=None):
    with closing(read_database(database)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM observations").fetchone() == (len(EVENTS) + 2,)
        book, enabled, test_mode = connection.execute(
            "SELECT book, enabled, test_mode FROM paper_automation_runs WHERE test_mode = 1"
        ).fetchone()
        assert (enabled, test_mode) == (0, 1)
        account, cash, shares, realized = connection.execute(
            "SELECT id, cash, shares, realized FROM paper_accounts WHERE id = ?", (book,)
        ).fetchone()
        assert (account, Decimal(cash), shares, Decimal(realized)) == (book, 1025, 0, 25)
        orders = connection.execute("""
            SELECT o.action, o.quantity, f.price, f.observation_id
            FROM paper_orders o LEFT JOIN paper_fills f ON f.order_id = o.id
            WHERE o.account_id = ? ORDER BY o.id
        """, (book,)).fetchall()
        assert [(action, quantity, Decimal(price), mark) for action, quantity, price, mark in orders] == [
            ("buy", 4, 100, 7), ("sell", 1, 110, 10), ("close", 3, 105, 16),
        ], orders
        pnl = connection.execute("""
            SELECT cash, shares, realized, unrealized FROM paper_pnl
            WHERE account_id = ? AND event = 'Fill' ORDER BY id
        """, (book,)).fetchall()
        assert [tuple(map(Decimal, row)) for row in pnl] == [
            (600, 4, 0, 0), (710, 3, 10, 30), (1025, 0, 25, 0),
        ], pnl
        jobs = connection.execute("""
            SELECT substr(candle, 12, 5), status, order_id FROM paper_automation_jobs
            WHERE id NOT LIKE 'smoke-refusal-%' ORDER BY candle
        """).fetchall()
        assert jobs == [
            ("14:34", "filled", 1), ("14:35", "no_order", None), ("14:36", "filled", 2),
            ("14:37", "no_order", None), ("14:38", "skipped", None), ("14:39", "no_order", None),
            ("14:40", "filled", 3),
        ], jobs
        captures = connection.execute("""
            SELECT c.snapshot_id, c.png, d.decision_json
            FROM decision_captures c JOIN decisions d ON d.id = c.decision_id
        """).fetchall()
        first_profile, = connection.execute(
            "SELECT profile_id FROM paper_portfolios WHERE id = ?", (LIVE_BOOK,)
        ).fetchone()
        other_profile, avatar, bio = connection.execute(
            "SELECT id, avatar, bio FROM workstation_profiles WHERE name = 'Smoke profile edited'"
        ).fetchone()
        assert first_profile != other_profile and avatar and bio == "Edited in the workstation browser."
        for profile, name, expected_cash, expected_shares in [
            (first_profile, "Default", 1000, 0),
            (first_profile, "Smoke portfolio edited", 1050, 2),
            (other_profile, "Default", 1000, 0),
        ]:
            paper_id, cash, shares = connection.execute("""
                SELECT p.id, a.cash, a.shares FROM paper_portfolios p JOIN paper_accounts a ON a.id = p.id
                WHERE p.profile_id = ? AND p.name = ?
            """, (profile, name)).fetchone()
            assert (Decimal(cash), shares) == (expected_cash, expected_shares)
            if expected_shares:
                starting, contribution = connection.execute("""
                    SELECT p.starting_cash, c.amount FROM paper_portfolios p
                    JOIN portfolio_contributions c ON c.portfolio_id = p.id WHERE p.id = ?
                """, (paper_id,)).fetchone()
                assert (Decimal(starting), Decimal(contribution)) == (1200, 100)
            orders = connection.execute("""
                SELECT o.action, o.quantity, f.price FROM paper_orders o
                JOIN paper_fills f ON f.order_id = o.id WHERE o.account_id = ?
            """, (paper_id,)).fetchall()
            assert [(action, quantity, Decimal(price)) for action, quantity, price in orders] == (
                [("buy", 2, 125)] if expected_shares else []
            )
    roles = Counter((call["snapshot_id"], call["role"], call["sha256"]) for call in calls)
    assert len(captures) == 16   # includes the Prompt 79 Ask again attempt (rate-limited)
    for snapshot, png, raw in captures:
        decision = json.loads(raw)
        digest = sha256(png).hexdigest()
        assert decision["capture"]["sha256"] == digest
        analyst_call = (snapshot, "analyst", digest)
        assert roles[analyst_call] > 0
        roles[analyst_call] -= 1
        if roles[analyst_call] == 0:
            del roles[analyst_call]
        candle = decision["facts"]["candle_timestamp"][11:16]
        if candle == "14:33" or (candle == "14:40" and any(call["agent"] and call["snapshot_id"] == snapshot for call in calls)):
            assert decision["status"] == "provider_error" and decision["reviewer"]["call"] == "not_sent"
        elif decision["analyst"].get("provider_issue"):
            assert decision["analyst"]["provider_issue"]["kind"] == "rate_limit"
            assert decision["reviewer"]["call"] == "not_sent"
        else:
            assert roles.pop((snapshot, "reviewer", digest)) == 1
    assert not roles, roles
    print("SQLite PASS: 3 fills, $1,025 cash, $25 realized; 7 automation captures and 3 manual attempts.", flush=True)
    print("SQLite PASS: profile edits and portfolio ownership persisted; one live portfolio owns its 2-share fill.", flush=True)
    check_wave78_sqlite(database, state=state)
    check_accounts_sqlite(database)
    check_csv_imports_sqlite(database)


def check_accounts_sqlite(database):
    with closing(read_database(database)) as connection:
        login, salt, digest = connection.execute(
            "SELECT login, password_salt, password_hash FROM profile_credentials").fetchone()
        assert login == "smoke.trader" and len(salt) == 16 and len(digest) == 32
        assert b"Smoke!Trader-2026" not in bytes(digest)
        profile = connection.execute("SELECT profile_id FROM profile_credentials").fetchone()[0]
        sessions = connection.execute(
            "SELECT count(*), sum(revoked_at IS NULL) FROM auth_sessions WHERE profile_id=?", (profile,)).fetchone()
        assert sessions[0] >= 1 and sessions[1] == 0, sessions
        version, raw = connection.execute(
            "SELECT version, preferences_json FROM account_preferences WHERE profile_id=?", (profile,)).fetchone()
        saved = json.loads(raw)
        assert version == 1 and saved["completed"] and saved["default_horizon"] == "long_term"
        assert saved["preferred_tickers"] == ["NVDA", "MSFT"]
        guided_row = connection.execute(
            "SELECT tier, status FROM guided_plans WHERE profile_id=?", (profile,)
        ).fetchone()
        assert guided_row == ("growth", "paused"), guided_row
        default_profile = connection.execute(
            "SELECT count(*) FROM profile_credentials WHERE profile_id='00000000-0000-4000-8000-000000000001'").fetchone()[0]
        assert default_profile == 0
    print("SQLite PASS: one scrypt credential (no plaintext), revoked sessions, versioned preferences; default profile stays passwordless.", flush=True)


def check_csv_imports_sqlite(database):
    """Prompt 87 B-ui: the paper CSV update and the watchlist append are stored as previewed, as flows, with no order."""
    with closing(read_database(database)) as connection:
        book, = connection.execute("SELECT id FROM paper_portfolios WHERE name='CSV import desk'").fetchone()
        held = connection.execute(
            "SELECT symbol, shares, cost_basis FROM paper_positions WHERE account_id=? AND shares>0 ORDER BY symbol", (book,)).fetchall()
        assert [(symbol, shares, Decimal(basis)) for symbol, shares, basis in held] == [("ZZZA", 5, 240), ("ZZZB", 3, 60)], held
        moved = connection.execute(
            "SELECT symbol, quantity, value, source FROM portfolio_adjustments WHERE book=? ORDER BY symbol", (book,)).fetchall()
        assert [(symbol, quantity, Decimal(value), source) for symbol, quantity, value, source in moved] == [
            ("ZZZA", 3, 150, "csv"), ("ZZZB", 3, 60, "csv")], moved
        assert connection.execute("SELECT count(*) FROM paper_orders WHERE account_id=?", (book,)).fetchone() == (0,)
        key, items = connection.execute("SELECT id, items FROM watchlists WHERE name='CSV import list'").fetchone()
        assert [item["symbol"] for item in json.loads(items)] == ["ZZZA", "ZZZC"], items
        batches = connection.execute("""SELECT mode, added, modified, removed, unchanged, rejected FROM import_batches
                                        WHERE book=? OR watchlist=? ORDER BY rowid""", (book, key)).fetchall()
        assert batches == [("update", 1, 1, 0, 0, 0), ("append", 1, 0, 0, 0, 1)], batches
    print("SQLite PASS: the CSV update and append are stored as previewed, as flows, with no order.", flush=True)


if __name__ == "__main__":
    serve(int(sys.argv[1]), Path(os.environ["INVEST_OBSERVATIONS_DB"]))
