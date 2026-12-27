"""Wave 2 backend: run settings and overrides, news/options endpoints, strategy signals, entry sizing and the
server-side exit engine (stops, trailing, take-profit, 0DTE flatten and routing). Deterministic, no network."""
import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pydantic import ValidationError

from backend import costs, decisions, main, news, option_chain, paper, paper_automation as pa, risk
from backend.decisions import SnapshotRequest
from backend.news import httpx
from backend.observations import initialize_database, record_observation
from backend.paper import process_live_account, transaction
from backend.risk import EASTERN

ENV = {news.KEY_NAME: "", news.ENABLE_NAME: "", "BULLWARD_AI_SUPERVISOR": "", "OPENAI_API_KEY": "",
       "WEBULL_API_KEY": "", "WEBULL_API_SECRET": "", "WEBULL_PAPER_API_KEY": "", "WEBULL_PAPER_API_SECRET": ""}


CLOCK = datetime(2026, 12, 15, 16, 0, tzinfo=UTC)   # Tuesday 11:00 ET, regular session


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return CLOCK if tz is None or tz is UTC else CLOCK.astimezone(tz)


def asgi(method, path, body=None, query=""):
    """Drive the FastAPI app without a lifespan or network (validation runs before handlers)."""
    payload = json.dumps(body).encode() if body is not None else b""
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "path": path,
             "raw_path": path.encode(), "query_string": query.encode(), "root_path": "", "scheme": "http",
             "server": ("127.0.0.1", 8000), "client": ("127.0.0.1", 5000),
             "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]}
    messages, sent = [{"type": "http.request", "body": payload, "more_body": False}], []

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    asyncio.run(main.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    data = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, json.loads(data) if data else None


def level1(price, ms, *, half_spread_bp=1.0, size=100):
    """A tight real-time Level 1 quote around ``price`` stamped ``ms`` (what the live stream stores)."""
    half = price * half_spread_bp / 10_000
    return {"bid": round(price - half, 4), "ask": round(price + half, 4), "bid_size": size, "ask_size": size,
            "last": price, "quote_time_ms": ms, "recv_ts_ms": ms}


def trade(db, symbol, price, at, **quote):
    ms = int(at.timestamp() * 1000)
    message = {"id": symbol, "price": price, "time": ms, "kind": "stock_snapshot", **level1(price, ms), **quote}
    return record_observation(db, message, at)


class Case(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory(dir=Path.cwd())
        self.db = Path(self.directory.name) / "wave2.sqlite3"
        initialize_database(self.db)
        self.env = patch.dict(os.environ, ENV)
        self.env.start()
        news.clear_cache()
        pa._option_polled.clear()
        self.clocks = [patch.object(module, "datetime", Clock) for module in (pa, decisions, paper)]
        for clock in self.clocks:
            clock.start()

    def tearDown(self):
        for clock in self.clocks:
            clock.stop()
        news.close()
        news._transport_override[0] = None
        news.clear_cache()
        self.env.stop()
        self.directory.cleanup()

    def rows(self, sql, *args):
        with closing(sqlite3.connect(self.db)) as c:
            c.row_factory = sqlite3.Row
            return [dict(r) for r in c.execute(sql, args)]

    def start(self, **settings):
        settings.setdefault("legacy_mode", True)
        return pa.start_automation(self.db, pa.AutomationStart(symbol="AAPL", book="live", **settings))

    def position(self, *, code="AAPL", instrument="stock", status="open", entry=100.0, plan=None, quantity=5,
                 opened=None, venue="local", entry_order=None, sizing=None, gates=None):
        state = self.start(mode="sma")
        run_id = state["run"]["id"]
        plan = plan or risk.build_exit_plan(entry, stop_distance=2, take_profit_r=2, trail_distance=3)
        with transaction(self.db) as c:
            run = pa._run(c, run_id)
            job = {"id": None, "symbol": code[:4].rstrip("0123456789") if instrument == "option" else code}
            pa._insert_position(c, run, job, code=code, instrument=instrument, venue=venue, quantity=quantity,
                                entry_price=entry, plan=plan, sizing=sizing or {"risk_quantity": 7, "max_loss": "10"},
                                gates=gates or {"ok": True, "reasons": []}, order_id=entry_order,
                                opened_at=None if status == "pending" else (opened or CLOCK).isoformat())
        return run_id, self.rows("SELECT * FROM automation_positions WHERE run=?", run_id)[0]

    def hold_shares(self, shares, basis="500"):
        with transaction(self.db) as c:
            c.execute("UPDATE paper_accounts SET shares=?, cost_basis=? WHERE id='live'", (shares, basis))


class OverrideValidationTests(Case):
    def test_unknown_override_key_is_rejected_with_422(self):
        with self.assertRaises(ValidationError):
            pa.AutomationStart(risk_overrides={"bogus": 1})
        status, body = asgi("POST", "/api/paper/automation/start", {"symbol": "AAPL", "risk_overrides": {"bogus": 1}})
        self.assertEqual(status, 422)
        self.assertIn("Unknown risk override", json.dumps(body))

    def test_non_numeric_and_non_finite_rejected(self):
        for bad in ("x", None, float("nan"), float("inf"), [1]):
            with self.assertRaises(ValidationError, msg=repr(bad)):
                pa.AutomationStart(risk_overrides={"risk_pct": bad})
        status, _ = asgi("POST", "/api/paper/automation/start", {"risk_overrides": {"risk_pct": "high"}})
        self.assertEqual(status, 422)

    def test_values_are_clamped_and_liquidity_only_tightens(self):
        got = pa.AutomationStart(risk_overrides={
            "risk_pct": 0.5, "max_contracts": 3.6, "allow_0dte": True, "option_stop_pct": 0.0,
            "max_spread_abs": 5, "min_volume": 1, "min_open_interest": 2_000, "max_quote_age_ms": 1_000,
        }).risk_overrides
        self.assertEqual(got["risk_pct"], 0.05)
        self.assertEqual(got["max_contracts"], 4)
        self.assertEqual(got["allow_0dte"], 1)
        self.assertEqual(got["option_stop_pct"], 0.05)
        self.assertEqual(got["max_spread_abs"], risk.OPTION_LIMITS.max_spread_abs)   # cannot loosen
        self.assertEqual(got["min_volume"], risk.OPTION_LIMITS.min_volume)           # cannot loosen
        self.assertEqual(got["min_open_interest"], 2_000)
        self.assertEqual(got["max_quote_age_ms"], 1_000)
        zero = pa._tightened(risk.ZERO_DTE_LIMITS, got)
        self.assertEqual(zero.min_open_interest, 2_000)
        self.assertEqual(zero.max_quote_age_ms, 1_000)
        self.assertEqual(zero.max_spread_abs, risk.ZERO_DTE_LIMITS.max_spread_abs)  # never looser than 0DTE base

    def test_strategy_names(self):
        self.assertEqual(pa.AutomationStart(strategy="rsi+ema+vwap").strategy, "RSI+EMA+VWAP")
        self.assertEqual(pa.AutomationStart(strategy="OpenAI").strategy, "ai")
        self.assertEqual(pa.AutomationStart(strategy="ema").strategy, "ema")
        self.assertIsNone(pa.AutomationStart().strategy)
        with self.assertRaises(ValidationError):
            pa.AutomationStart(strategy="martingale")

    def test_effective_risk_uses_level_unless_overridden(self):
        self.assertEqual(pa.effective_risk({}, "aggressive")["risk_pct"], risk.RISK_PCT["aggressive"])
        self.assertEqual(pa.effective_risk({"risk_pct": 0.002}, "aggressive")["risk_pct"], 0.002)


class EndpointTests(Case):
    def test_options_endpoint(self):
        status, body = asgi("GET", "/api/automation/options")
        self.assertEqual(status, 200)
        names = [s["name"] for s in body["strategies"]]
        self.assertTrue({"sma", "ai", "RSI+EMA+VWAP", "MACD+RSI", "ORB+VWAP", "RSI+ADX"} <= set(names))
        self.assertTrue(all({"name", "label", "description"} <= set(s) for s in body["strategies"]))
        self.assertEqual(set(body["risk_defaults"]), set(pa.RISK_BOUNDS))
        self.assertTrue(all(isinstance(v, (int, float)) for v in body["risk_defaults"].values()))
        self.assertIs(body["news_available"], False)
        self.assertIs(body["ignore_news_default"], False)
        self.assertEqual((body["news_mode_default"], body["news_modes"]), ("auto", ["auto", "off"]))
        self.assertEqual(body["risk_pct_by_level"], risk.RISK_PCT)
        self.assertTrue({"max_position_pct", "reduce_fraction", "stock_slippage"} <= set(body["risk_defaults"]))

    def test_news_without_key_is_unavailable_not_an_error(self):
        status, body = asgi("GET", "/api/news", query="symbol=AAPL")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "unavailable")
        self.assertEqual(body["items"], [])
        self.assertEqual(body["ticker"], "AAPL")

    def test_news_uses_async_fetch_with_mock_transport(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"status": "OK", "results": [{
                "id": "n1", "title": "Apple ships", "published_utc": "2026-12-15T14:00:00Z",
                "article_url": "https://example.com/n1", "tickers": ["AAPL"], "publisher": {"name": "Wire"}}]})

        with patch.dict(os.environ, {news.KEY_NAME: "test-key-not-secret"}):
            news.install_transport(httpx.MockTransport(handler))
            status, body = asgi("GET", "/api/news", query="symbol=aapl&limit=3")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertEqual([i["title"] for i in body["items"]], ["Apple ships"])
        self.assertEqual(seen[0].url.params["limit"], "3")
        self.assertNotIn("test-key-not-secret", json.dumps(body))

    def test_news_limit_bounds(self):
        self.assertEqual(asgi("GET", "/api/news", query="limit=21")[0], 422)
        self.assertEqual(asgi("GET", "/api/news", query="limit=0")[0], 422)


class MigrationTests(Case):
    def test_version_one_database_gains_automation_tables(self):
        from backend import database
        path = Path(self.directory.name) / "old.sqlite3"
        with patch.object(database, "SCHEMA_VERSION", 1):
            database.migrate_database(path)
        with closing(sqlite3.connect(path)) as c:
            self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertIsNone(c.execute("SELECT 1 FROM sqlite_master WHERE name='automation_positions'").fetchone())
        database.migrate_database(path)
        database.migrate_database(path.with_name("bars.sqlite3"), database.BARS)
        with closing(sqlite3.connect(path)) as c:
            self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], database.SCHEMA_VERSION)
            self.assertEqual(c.execute("SELECT version FROM schema_metadata").fetchone()[0], database.SCHEMA_VERSION)
            names = {r[0] for r in c.execute("SELECT name FROM sqlite_master")}
        self.assertTrue({"automation_run_settings", "automation_signals", "automation_positions",
                         "automation_positions_active"} <= names)


class RunEndpointTests(Case):
    def setUp(self):
        super().setUp()
        self.feed = patch.object(main.app.state, "feed", type("Feed", (), {"db_path": self.db})(), create=True)
        self.feed.start()

    def tearDown(self):
        self.feed.stop()
        super().tearDown()

    def test_start_and_read_state_over_http(self):
        status, body = asgi("POST", "/api/paper/automation/start", {
            "symbol": "AAPL", "book": "live", "strategy": "ORB+VWAP", "ignore_news": True, "supervisor": False,
            "risk_overrides": {"risk_pct": 0.02, "stock_take_profit_r": 3}})
        self.assertEqual(status, 201, body)
        status, state = asgi("GET", f"/api/paper/automation/{body['run']['id']}")
        self.assertEqual(status, 200)
        for key in ("strategy", "ignore_news", "risk_overrides", "symbols", "positions", "flatten_at", "gates",
                    "sizing"):
            self.assertIn(key, state)
        self.assertEqual(state["strategy"], "ORB+VWAP")
        self.assertEqual(state["risk_overrides"], {"risk_pct": 0.02, "stock_take_profit_r": 3.0})
        self.assertEqual(state["risk_effective"]["stock_take_profit_r"], 3.0)


class RunSettingsTests(Case):
    def test_default_start_keeps_mode_and_reports_policy(self):
        state = self.start(mode="sma")
        self.assertEqual(state["run"]["strategy"], pa.STRATEGY_ID)  # desk label unchanged
        self.assertEqual(state["strategy"], "sma")
        self.assertIs(state["ignore_news"], False)
        self.assertEqual(state["news_mode"], "auto")
        self.assertIs(state["supervisor"], False)
        self.assertEqual(state["risk_overrides"], {})
        self.assertIsNone(state["flatten_at"])
        [entry] = state["symbols"]
        self.assertEqual((entry["symbol"], entry["mode"], entry["signal"], entry["sizing"]), ("AAPL", "sma", None, None))
        self.assertEqual(entry["news"]["status"], "not_applicable")
        self.assertEqual(state["positions"], [])

    def test_combined_strategy_runs_deterministically(self):
        state = self.start(strategy="MACD+RSI", ignore_news=False, risk_overrides={"risk_pct": 0.004})
        self.assertEqual(state["strategy"], "MACD+RSI")
        self.assertEqual(state["run"]["strategy_name"], "MACD+RSI")
        self.assertEqual(state["run"]["strategy"], "macd+rsi-v1")
        self.assertIs(state["ignore_news"], False)
        self.assertEqual(state["risk_overrides"], {"risk_pct": 0.004})
        self.assertEqual(self.rows("SELECT mode FROM run_symbols")[0]["mode"], "sma")
        from backend import run_handoff
        with pa._reader(self.db) as reader:
            restored = run_handoff.settings(reader, "live")
        self.assertEqual(restored["strategy"], "MACD+RSI")
        self.assertEqual(restored["risk_overrides"], {"risk_pct": 0.004})

    def test_combined_with_supervisor_uses_ai_path(self):
        self.start(strategy="RSI+ADX", supervisor=True, mode="openai")
        self.assertEqual(self.rows("SELECT mode FROM run_symbols")[0]["mode"], "openai")

    def test_edge_trigger(self):
        self.assertEqual(pa._edge(1, None), "up")
        self.assertIsNone(pa._edge(1, 1))
        self.assertEqual(pa._edge(-1, 1), "down")
        self.assertIsNone(pa._edge(0, -1))


class ClaimCandleTests(Case):
    """End to end through claim_candle -> create_snapshot -> evaluate_strategy -> paper order + managed position."""

    def seed(self, prices, start):
        for minute, price in enumerate(prices):
            at = start + timedelta(minutes=minute, seconds=5)
            trade(self.db, "AAPL", price, at)
            trade(self.db, "AAPL", price + 0.05, at + timedelta(seconds=20))

    def test_combined_strategy_buy_creates_position_with_exit_plan(self):
        now = CLOCK.replace(second=0, microsecond=0)
        start = now - timedelta(minutes=40)
        prices = [100 - 0.2 * i for i in range(25)] + [95.2 + 0.6 * i for i in range(15)]
        self.seed(prices, start)
        state = self.start(strategy="RSI+EMA+VWAP")
        run_id = state["run"]["id"]
        with transaction(self.db) as c:
            c.execute("UPDATE paper_automation_runs SET started_at=? WHERE id=?", (start.isoformat(), run_id))
        fake = {"value": 1}
        with patch.object(pa.indicators, "evaluate_strategy", lambda name, bars: {
                "strategy": name, "signal": fake["value"], "score": 0.8, "confidence": 0.7, "ready": True,
                "agreement": "weighted_vote", "threshold": 0.5, "regime": "trend", "bar_count": len(bars),
                "votes": {"rsi": {"signal": 1, "weight": 1.0, "confidence": 0.7, "ready": True, "reason": "r"}},
                "reasons": ["rsi: r"]}):
            candle = now - timedelta(minutes=3)
            trade(self.db, "AAPL", prices[-1] + 0.05, CLOCK - timedelta(seconds=1))   # fresh L1 for the entry gate
            result = pa.claim_candle(self.db, run_id, SnapshotRequest(symbol="AAPL", timestamp=candle), "Webull")
            self.assertEqual(result["status"], "pending", result)
            self.assertIn("RSI+EMA+VWAP signalled up", result["reason"])
            # Same state on the next candle: no new order (edge-triggered) and no second managed entry.
            again = pa.claim_candle(self.db, run_id,
                                    SnapshotRequest(symbol="AAPL", timestamp=candle + timedelta(minutes=1)), "Webull")
            self.assertEqual(again["status"], "no_order")
        state = pa.automation_state(self.db, run_id)
        signal = state["symbols"][0]["signal"]
        self.assertEqual((signal["strategy"], signal["signal"], signal["regime"]), ("RSI+EMA+VWAP", 1, "trend"))
        self.assertEqual(signal["votes"][0]["name"], "rsi")
        [position] = state["positions"]
        self.assertEqual(position["status"], "pending")
        self.assertEqual(set(position["exit_plan"]),
                         {"stop_loss", "take_profit", "trail_distance", "time_cutoff", "zero_dte"})
        self.assertLess(position["exit_plan"]["stop_loss"], float(position["entry_price"]))
        self.assertGreater(position["exit_plan"]["take_profit"], float(position["entry_price"]))
        self.assertGreaterEqual(position["sizing"]["risk_quantity"], 1)
        self.assertIn("max_loss", position["sizing"])
        self.assertEqual(position["gates"]["ok"], True)
        snapshot = json.loads(self.rows("SELECT snapshot_json FROM decision_snapshots")[0]["snapshot_json"])
        self.assertEqual(snapshot["ai_policy"], {"ignore_news": False, "news_mode": "auto", "supervisor": False})
        sizing = snapshot["facts"]["sizing"]
        self.assertEqual(sizing["quantity"], position["quantity"])
        self.assertEqual(Decimal(sizing["equity"]), Decimal(snapshot["facts"]["sizing_basis"]["equity"]))
        self.assertEqual(state["symbols"][0]["sizing"]["quantity"], position["quantity"])
        self.assertEqual(snapshot["facts"]["strategy_signal"]["crossover"], "up")
        self.assertIs(snapshot["facts"]["allow_0dte"], False)

        # The fill activates the position at the actual fill price: the trade plus the modeled spread and slippage.
        trade(self.db, "AAPL", 103.0, CLOCK + timedelta(seconds=1))
        process_live_account(self.db)
        events = pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=2))
        self.assertIn((position["id"], "open"), events)
        opened = pa.automation_state(self.db, run_id)["positions"][0]
        self.assertEqual(opened["status"], "open")
        self.assertAlmostEqual(float(opened["entry_price"]), 103.0 + costs.fill_friction("AAPL", 103.0), places=5)

    def test_legacy_sma_run_records_signal_without_changing_orders(self):
        now = CLOCK.replace(second=0, microsecond=0)
        start = now - timedelta(minutes=10)
        self.seed([10, 10, 10, 9, 9, 12, 12, 12, 12], start)
        state = self.start(mode="sma")
        run_id = state["run"]["id"]
        with transaction(self.db) as c:
            c.execute("UPDATE paper_automation_runs SET started_at=? WHERE id=?", (start.isoformat(), run_id))
        result = pa.claim_candle(self.db, run_id, SnapshotRequest(symbol="AAPL", timestamp=start + timedelta(minutes=6)),
                                 "Webull")
        self.assertIn(result["status"], ("pending", "no_order"), result)
        signal = pa.automation_state(self.db, run_id)["symbols"][0]["signal"]
        self.assertEqual(signal["strategy"], "sma")
        self.assertIn(signal["signal"], (-1, 0, 1))


class StockEntryTests(Case):
    def snapshot(self, cash="1000", close=100.0, bars=20, spread=1.0):
        candles = [{"timestamp": f"2026-12-15T15:{i:02d}:00Z", "open": close, "high": close + spread / 2,
                    "low": close - spread / 2, "close": close, "volume": 100} for i in range(bars)]
        return {"facts": {"close": close, "candle_timestamp": candles[-1]["timestamp"],
                          "account": {"cash": cash, "shares": 0}}, "candles": candles}

    def test_atr_stop_and_risk_based_quantity(self):
        cfg = {"risk_overrides": {"max_position_pct": 1.0}}
        qty, entry = pa._stock_entry(self.snapshot(), cfg, "balanced", order_size=50)
        plan = entry["plan"]
        self.assertEqual(entry["sizing"]["stop_basis"], "atr")
        self.assertAlmostEqual(plan.entry_price - plan.stop_loss, 1.5)        # ATR 1.0 * 1.5
        self.assertAlmostEqual(plan.take_profit - plan.entry_price, 3.0)      # 2R
        self.assertAlmostEqual(plan.trail_distance, 1.0)
        # floor(1000 * 0.01 / (1.5 + 0.01)) = 6 shares; the legacy order_size argument no longer drives quantity.
        self.assertEqual((qty, entry["sizing"]["risk_quantity"], entry["sizing"]["limited_by"]), (6, 6, "risk"))
        self.assertEqual(entry["sizing"]["dollars_at_risk"], "9.06")       # 6 * (1.5 + 0.01)
        self.assertEqual(entry["sizing"]["stop_distance"], 1.5)

    def test_risk_level_changes_quantity(self):
        cfg = {"risk_overrides": {"max_position_pct": 1.0}}
        sizes = {level: pa._stock_entry(self.snapshot(), cfg, level)[0] for level in risk.RISK_PCT}
        # floor(1000 * pct / 1.51): 0.5% -> 3, 1% -> 6, 1.5% -> 9.
        self.assertEqual(sizes, {"conservative": 3, "balanced": 6, "aggressive": 9})

    def test_quantity_scales_with_portfolio_equity(self):
        cfg = {"risk_overrides": {"max_position_pct": 1.0}}
        sizes = []
        for equity in ("1000", "10000", "100000"):
            snap = self.snapshot(cash="1000000")
            snap["facts"]["sizing_basis"] = {"equity": equity, "cash": "1000000", "held": {}}
            sizes.append(pa._stock_entry(snap, cfg, "balanced")[0])
        self.assertEqual(sizes, [6, 66, 662])

    def test_position_cap_cash_cap_and_rejection(self):
        qty, entry = pa._stock_entry(self.snapshot(), {"risk_overrides": {}}, "balanced")
        # Default 25% of $1,000 equity at $100 = 2 shares, below the 6-share risk quantity.
        self.assertEqual((qty, entry["sizing"]["limited_by"]), (2, "notional"))
        cfg = {"risk_overrides": {"risk_pct": 0.05, "max_position_pct": 1.0}}
        snap = self.snapshot(cash="250")
        snap["facts"]["sizing_basis"] = {"equity": "5000", "cash": "250", "held": {}}
        qty, entry = pa._stock_entry(snap, cfg, "balanced")
        self.assertEqual((qty, entry["sizing"]["limited_by"]), (2, "cash"))
        qty, reason = pa._stock_entry(self.snapshot(cash="50"), {"risk_overrides": {}}, "balanced")
        self.assertEqual(qty, 0)
        self.assertIn("share", reason)
        held = self.snapshot()
        held["facts"]["sizing_basis"] = {"equity": "1000", "cash": "750", "held": {"AAPL": "250"}}
        held["facts"]["symbol"] = "AAPL"
        qty, reason = pa._stock_entry(held, {"risk_overrides": {}}, "balanced")
        self.assertEqual(qty, 0)
        self.assertIn("maximum share of equity", reason)

    def test_percent_fallback_without_atr(self):
        qty, entry = pa._stock_entry(self.snapshot(bars=3), {"risk_overrides": {"stock_stop_pct": 0.02}},
                                     "balanced")
        self.assertEqual(entry["sizing"]["stop_basis"], "pct")
        self.assertAlmostEqual(entry["plan"].stop_loss, 98.0)
        self.assertIsNone(entry["plan"].trail_distance)


class OptionPlanTests(Case):
    def plan(self, zero=False, **quote):
        q = dict(symbol="SPY261218C00500000", kind="CALL", strike=500.0, expiry="2026-12-18", bid=2.0, ask=2.05,
                 bid_size=50, ask_size=50, volume=5_000, open_interest=5_000, quote_time_ms=NOW_MS - 500,
                 recv_ts_ms=NOW_MS - 400, **quote)
        exit_plan = risk.build_exit_plan(2.05, stop_pct=0.35, take_profit_pct=0.5, trail_pct=0.2)
        return dict(action="buy", quantity=4, code=q["symbol"], limit="2.05", premium="820", quote=q,
                    exit_plan=exit_plan.to_dict(), sizing={"risk_quantity": 4}, zero_dte=zero,
                    gates={"ok": True, "reasons": [], "metrics": {"spot_time_ms": NOW_MS - 300}})

    def facts(self):
        return {"symbol": "SPY", "sma": {"crossover": "up"}, "risk_level": "balanced",
                "account": {"cash": "100000", "option_power": "100000", "value": "100000", "positions": []}}

    def test_candidate_receives_run_policy(self):
        seen = {}

        def candidate(db, facts, now=None):
            seen.update(facts)
            return {"reason": "No crossover."}

        cfg = {"strategy": "RSI+ADX", "allow_0dte": True,
               "risk_overrides": {"risk_pct": 0.003, "max_contracts": 2, "option_stop_pct": 0.4}}
        with patch.object(pa.option_strategy, "candidate", candidate):
            pa._option_plan(self.db, self.facts(), cfg, "balanced", "down", now=NOW)
        self.assertIs(seen["allow_0dte"], True)
        self.assertEqual(seen["risk_pct"], 0.003)
        self.assertEqual(seen["max_contracts"], 2)
        self.assertEqual(seen["option_exits"]["stop_pct"], 0.4)
        self.assertEqual(seen["sma"]["crossover"], "down")   # combined strategy picks the option direction

    def test_tightened_gate_rejects(self):
        cfg = {"strategy": "sma", "allow_0dte": False, "risk_overrides": {"min_open_interest": 10_000}}
        with patch.object(pa.option_strategy, "candidate", lambda db, facts, now=None: self.plan()):
            plan = pa._option_plan(self.db, self.facts(), cfg, "balanced", None, now=NOW)
        self.assertNotIn("action", plan)
        self.assertIn("open_interest_too_low", plan["reason"])

    def test_zero_dte_resized_with_zero_dte_exits(self):
        cfg = {"strategy": "sma", "allow_0dte": True, "risk_overrides": {"zero_dte_stop_pct": 0.5}}
        with patch.object(pa.option_strategy, "candidate", lambda db, facts, now=None: self.plan(zero=True,
                          )):
            plan = pa._option_plan(self.db, self.facts(), cfg, "balanced", None, now=NOW)
        self.assertEqual(plan["action"], "buy")
        self.assertAlmostEqual(plan["exit_plan"]["stop_loss"], 2.05 * 0.5)
        # floor(100000 * 0.01 / ((2.05 * 0.5 + 0.025) * 100)) = 9 contracts.
        self.assertEqual(plan["quantity"], 9)


NOW = datetime(2026, 12, 18, 17, 0, tzinfo=UTC)   # 12:00 ET
NOW_MS = int(NOW.timestamp() * 1000)


class ExitEngineStockTests(Case):
    def test_intrabar_stop_routes_sell_and_closes_on_fill(self):
        base = CLOCK.replace(second=0, microsecond=0) - timedelta(minutes=6)
        self.hold_shares(5)
        run_id, row = self.position(opened=base)
        trade(self.db, "AAPL", 100.5, base + timedelta(minutes=2, seconds=5))
        trade(self.db, "AAPL", 97.5, base + timedelta(minutes=2, seconds=30))    # low through the 98 stop
        trade(self.db, "AAPL", 99.0, base + timedelta(minutes=2, seconds=50))    # recovers by the close
        events = pa.monitor_exits(self.db, now=base + timedelta(minutes=4))
        self.assertIn((row["id"], "stop_loss", "submitted"), events)
        [order] = self.rows("SELECT * FROM paper_orders")
        self.assertEqual((order["side"], order["quantity"], order["status"]), ("sell", 5, "pending"))
        exiting = self.rows("SELECT * FROM automation_positions")[0]
        self.assertEqual((exiting["status"], exiting["exit_reason"]), ("exiting", "stop_loss"))
        # Exactly one SELL even if the engine runs again before the fill.
        pa.monitor_exits(self.db, now=base + timedelta(minutes=4, seconds=3))
        self.assertEqual(len(self.rows("SELECT * FROM paper_orders")), 1)
        trade(self.db, "AAPL", 97.9, CLOCK + timedelta(seconds=1))
        process_live_account(self.db)
        events = pa.monitor_exits(self.db, now=CLOCK + timedelta(seconds=2))
        self.assertIn((row["id"], "closed"), events)
        closed = pa.automation_state(self.db, run_id)
        self.assertEqual(closed["positions"], [])
        self.assertEqual(closed["exits"][0]["exit_reason"], "stop_loss")
        self.assertAlmostEqual(float(closed["exits"][0]["exit_price"]), 97.9 - costs.fill_friction("AAPL", 97.9), places=5)
        self.assertEqual(self.rows("SELECT shares FROM paper_accounts WHERE id='live'")[0]["shares"], 0)

    def test_a_local_exit_waits_for_the_regular_session(self):
        """A local market order fills in regular hours only, so the exit is not sent, and not reported stuck, before."""
        self.position()
        self.hold_shares(5)
        evening, opened = datetime(2026, 12, 15, 22, 0, tzinfo=UTC), datetime(2026, 12, 16, 14, 30, tzinfo=UTC)
        trade(self.db, "AAPL", 90, evening)
        pa.monitor_exits(self.db, now=evening + timedelta(seconds=1))
        self.assertEqual(self.rows("SELECT * FROM paper_orders"), [])
        self.assertEqual(self.rows("SELECT status FROM automation_positions"), [{"status": "open"}])
        trade(self.db, "AAPL", 90, opened)
        with patch(__name__ + ".CLOCK", opened + timedelta(seconds=1)):
            pa.monitor_exits(self.db, now=opened + timedelta(seconds=1))
            self.assertEqual(self.rows("SELECT side, status FROM paper_orders"), [{"side": "sell", "status": "pending"}])

    def test_an_exit_order_that_rests_overnight_is_not_reported_stuck(self):
        self.position()
        self.hold_shares(5)
        close, opened = datetime(2026, 12, 15, 21, 0, tzinfo=UTC), datetime(2026, 12, 16, 14, 30, tzinfo=UTC)
        with transaction(self.db) as c:
            order = paper.submit_order(c, "live", "AAPL", "sell", "last-candle", 5, None)
            c.execute("UPDATE automation_positions SET status='exiting', exit_order=?, exit_at=?", (order["id"], close.isoformat()))

        def alert(moment):
            pa.monitor_exits(self.db, now=moment)
            return self.rows("SELECT json_extract(sizing,'$.exit_alert.code') AS code FROM automation_positions")[0]["code"]
        for moment in (close + timedelta(minutes=5), opened - timedelta(minutes=1), opened + timedelta(seconds=30)):
            self.assertIsNone(alert(moment))
        self.assertEqual(alert(opened + timedelta(minutes=3)), "exit_stuck")

    def test_trailing_stop_uses_stored_high_water(self):
        base = CLOCK.replace(second=0, microsecond=0) - timedelta(minutes=8)
        self.hold_shares(5)
        _, row = self.position(opened=base, plan=risk.build_exit_plan(100, stop_distance=5, trail_distance=2))
        trade(self.db, "AAPL", 104.0, base + timedelta(minutes=2, seconds=10))
        events = pa.monitor_exits(self.db, now=base + timedelta(minutes=3, seconds=1))
        self.assertEqual(events, [])
        stored = self.rows("SELECT high_water, last_bar FROM automation_positions")[0]
        self.assertEqual(stored["high_water"], 104.0)
        self.assertIsNotNone(stored["last_bar"])
        trade(self.db, "AAPL", 101.9, base + timedelta(minutes=3, seconds=30))   # below 104 - 2
        events = pa.monitor_exits(self.db, now=base + timedelta(minutes=3, seconds=40))
        self.assertIn((row["id"], "trailing_stop", "submitted"), events)

    def test_take_profit_on_latest_trade(self):
        base = CLOCK - timedelta(seconds=20)
        self.hold_shares(5)
        _, row = self.position(opened=base)
        trade(self.db, "AAPL", 104.5, base + timedelta(seconds=10))      # TP = 100 + 2 * 2
        events = pa.monitor_exits(self.db, now=base + timedelta(seconds=15))
        self.assertIn((row["id"], "take_profit", "submitted"), events)

    def test_position_closed_by_strategy_sell_is_reconciled(self):
        self.hold_shares(0)
        _, row = self.position()
        events = pa.monitor_exits(self.db)
        self.assertIn((row["id"], "closed"), events)
        self.assertEqual(self.rows("SELECT exit_reason FROM automation_positions")[0]["exit_reason"], "position_closed")

    def test_rejected_entry_cancels_pending_position(self):
        with transaction(self.db) as c:
            c.execute("""INSERT INTO paper_orders (id, account_id, request_id, symbol, action, side, quantity,
                         submitted_at, after_id, status, reason) VALUES (7, 'live', 'r', 'AAPL', 'buy', 'buy', 1,
                         '2026-12-15T15:00:00+00:00', 0, 'rejected', 'No cash.')""")
        _, row = self.position(status="pending", entry_order=7)
        self.assertIn((row["id"], "cancelled"), pa.monitor_exits(self.db))


class ExitEngineOptionTests(Case):
    CODE = "SPY261218C00500000"   # expires 2026-12-18

    def setUp(self):
        super().setUp()
        self.submitted = []

    def hold_contracts(self, qty=2):
        with transaction(self.db) as c:
            c.execute("INSERT OR REPLACE INTO contracts VALUES ('live', ?, ?, '400', '2.0', ?)",
                      (self.CODE, qty, NOW.isoformat()))

    def submit(self, db, book, code, option, side, qty, limit, ref, job=None):
        self.submitted.append((book, code, option, side, qty, limit))
        with transaction(db) as c:
            c.execute("DELETE FROM contracts WHERE book=? AND code=?", (book, code))
            c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",
                      (ref, book, code, side, qty, str(limit), "filled", NOW.isoformat(), None))
        return "filled", f"{side} {qty} {code} at {limit}"

    def quotes(self, bid, ask=None, at=None):
        ms = int(at.timestamp() * 1000) if at else NOW_MS
        return lambda codes: {c: {"bid": bid, "ask": ask or bid + 0.05, "time": ms, "quote_time_ms": ms}
                              for c in codes}

    def zero_plan(self):
        return risk.build_exit_plan(2.0, stop_pct=0.25, take_profit_pct=0.3, trail_pct=0.15,
                                    expiry="2026-12-18", now=NOW)

    def test_restart_recovers_protective_option_claim_before_and_after_ticket_commit(self):
        self.hold_contracts()
        _, row = self.position(code=self.CODE, instrument="option", entry=2, quantity=2, plan=self.zero_plan())
        with transaction(self.db) as c:
            c.execute("""UPDATE automation_positions SET status='exiting',exit_at=?,exit_attempts=1,
                sizing=json_set(sizing,'$.exit_dispatch_ref','before-ticket') WHERE id=?""",
                      (NOW.isoformat(), row["id"]))
        pa.stop_previous_runs(self.db)
        [current] = self.rows("SELECT * FROM automation_positions WHERE id=?", row["id"])
        self.assertEqual(current["status"], "open")
        self.assertEqual(self.rows("SELECT * FROM tickets"), [])
        from backend import venues

        with transaction(self.db) as c:
            c.execute("""UPDATE automation_positions SET status='exiting',
                sizing=json_set(sizing,'$.exit_dispatch_ref','after-ticket') WHERE id=?""", (row["id"],))
        with self.assertRaisesRegex(ValueError, "protective position claim"):
            venues.submit(self.db, "live", self.CODE, True, "SELL", 1, Decimal("1.25"), "wrong-ticket",
                          protective=True, position_id=row["id"], execution_as_of=NOW,
                          execution_quote=self.quotes(1.25, at=NOW)([self.CODE])[self.CODE])
        self.assertEqual(self.rows("SELECT qty FROM contracts"), [{"qty": 2}])
        venues.submit(self.db, "live", self.CODE, True, "SELL", 1, Decimal("1.25"), "after-ticket",
                      protective=True, position_id=row["id"], execution_as_of=NOW,
                      execution_quote=self.quotes(1.30, at=NOW)([self.CODE])[self.CODE])
        self.assertEqual(self.rows("SELECT exit_ref FROM automation_positions WHERE id=?", row["id"]),
                         [{"exit_ref": "after-ticket"}])
        with transaction(self.db) as c:
            # Simulate a missing position link despite a durable, exact ticket.
            c.execute("UPDATE automation_positions SET exit_ref=NULL WHERE id=?", (row["id"],))
        pa.stop_previous_runs(self.db)
        pa.stop_previous_runs(self.db)
        self.assertIn((row["id"], "partial"), pa.monitor_exits(self.db, now=NOW))
        self.assertEqual(self.rows("SELECT qty FROM contracts"), [{"qty": 1}])
        self.assertEqual(self.rows("SELECT id, price FROM tickets"), [{"id": "after-ticket", "price": "1.30"}])
        [settled] = self.rows("SELECT * FROM automation_positions WHERE id=?", row["id"])
        self.assertNotIn("exit_dispatch_ref", json.loads(settled["sizing"]))
        self.assertNotIn("exit_fill", json.loads(settled["sizing"]))

    def test_partial_exit_clears_dispatch_ref_and_prevents_restart_reattach(self):
        self.hold_contracts(2)
        _, row = self.position(code=self.CODE, instrument="option", entry=2, quantity=2, plan=self.zero_plan())
        from backend import venues

        with transaction(self.db) as c:
            c.execute("""UPDATE automation_positions SET status='exiting', exit_at=?, exit_attempts=1,
                sizing=json_set(sizing,'$.exit_dispatch_ref','first-partial') WHERE id=?""",
                      (NOW.isoformat(), row["id"]))
        venues.submit(self.db, "live", self.CODE, True, "SELL", 1, Decimal("1.25"), "first-partial",
                      protective=True, position_id=row["id"], execution_as_of=NOW,
                      execution_quote=self.quotes(1.25, at=NOW)([self.CODE])[self.CODE])
        self.assertIn((row["id"], "partial"), pa.monitor_exits(self.db, now=NOW))
        [after_partial] = self.rows("SELECT * FROM automation_positions WHERE id=?", row["id"])
        self.assertEqual((after_partial["status"], after_partial["quantity"], after_partial["exit_ref"]),
                         ("open", 1, None))
        self.assertNotIn("exit_dispatch_ref", json.loads(after_partial["sizing"]))

        # A later claim that crashes before setting a new dispatch ref must never re-attach first-partial.
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET status='exiting', exit_at=? WHERE id=?",
                      ((NOW + timedelta(seconds=30)).isoformat(), row["id"]))
        pa.stop_previous_runs(self.db)
        [recovered] = self.rows("SELECT * FROM automation_positions WHERE id=?", row["id"])
        self.assertIsNone(recovered["exit_ref"])
        self.assertEqual(recovered["quantity"], 1)
        self.assertNotEqual(recovered["status"], "closed")
        self.assertEqual(self.rows("SELECT qty FROM contracts"), [{"qty": 1}])

    def test_webull_partial_sell_scale_out_and_reopen_clear_dispatch_refs(self):
        from backend import exits as exit_mod

        plan = risk.build_exit_plan(100.0, stop_pct=0.05, take_profit_pct=0.10, trail_pct=0.03)
        profile = exit_mod.default_profile("swing")
        state = exit_mod.open_state(profile, "long", 100.0, 10, 2.0)
        exit_state = json.dumps({"profile": profile.to_dict(), "state": state.to_dict(), "pending": None})
        run_id, row = self.position(code="SPY", instrument="stock", venue="webull",
                                    entry=100, quantity=10, plan=plan)
        with transaction(self.db) as c:
            run = pa._run(c, run_id)
            pa._insert_position(c, run, {"id": None, "symbol": "QQQ"}, code="QQQ", instrument="stock", venue="webull",
                                quantity=5, entry_price=200, plan=plan, sizing={"risk_quantity": 5, "max_loss": "10"},
                                gates={"ok": True, "reasons": []}, opened_at=CLOCK.isoformat())
        [fixed] = self.rows("SELECT * FROM automation_positions WHERE run=? AND symbol='QQQ'", run_id)
        snap = json.dumps({
            "cash": "5000", "buying_power": "5000", "option_power": "5000",
            "position_details": [{"symbol": "SPY", "shares": "6"}],
            "broker_orders": [{"ref": "wb-partial", "code": "SPY", "side": "SELL", "status": "cancelled",
                               "filled_qty": "4", "price": "105.00"}],
        })
        with transaction(self.db) as c:
            c.execute("INSERT OR REPLACE INTO sandbox_book (book, fingerprint, snapshot) VALUES ('live', 'fp', ?)",
                      (snap,))
            c.execute("""UPDATE automation_positions SET status='exiting', exit_ref='wb-partial', exit_state=?,
                sizing=json_set(sizing,'$.exit_dispatch_ref','wb-partial') WHERE id=?""",
                      (exit_state, row["id"]))
            c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",
                      ("wb-partial", "live", "SPY", "SELL", 10, "105.00", "cancelled", NOW.isoformat(), None))
        self.assertIn((row["id"], "partial"), pa.monitor_exits(self.db, now=NOW))
        [after] = self.rows("SELECT * FROM automation_positions WHERE id=?", row["id"])
        self.assertEqual((after["status"], after["quantity"], after["exit_ref"]), ("open", 6, None))
        self.assertNotIn("exit_dispatch_ref", json.loads(after["sizing"]))
        self.assertNotIn("exit_fill", json.loads(after["sizing"]))
        self.assertEqual(json.loads(after["exit_state"])["state"]["remaining_quantity"], 6.0)

        # Scale-out (_settle_reduce) partial sale also clears dispatch refs.
        data = json.loads(after["exit_state"])
        data["pending"] = {"quantity": 2, "levels": 1}
        snap2 = json.dumps({
            "cash": "5200", "buying_power": "5200", "option_power": "5200",
            "position_details": [{"symbol": "SPY", "shares": "4"}],
            "broker_orders": [{"ref": "wb-scale", "code": "SPY", "side": "SELL", "status": "filled",
                               "filled_qty": "2", "price": "106.00"}],
        })
        with transaction(self.db) as c:
            c.execute("UPDATE sandbox_book SET snapshot=? WHERE book='live'", (snap2,))
            c.execute("""UPDATE automation_positions SET status='exiting', exit_ref='wb-scale', exit_state=?,
                sizing=json_set(sizing,'$.exit_dispatch_ref','wb-scale') WHERE id=?""",
                      (json.dumps(data), row["id"]))
            c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",
                      ("wb-scale", "live", "SPY", "SELL", 2, "106.00", "filled", NOW.isoformat(), None))
        self.assertIn((row["id"], "partial"), pa.monitor_exits(self.db, now=NOW + timedelta(seconds=20)))
        [scaled] = self.rows("SELECT * FROM automation_positions WHERE id=?", row["id"])
        self.assertEqual((scaled["status"], scaled["quantity"]), ("open", 4))
        self.assertNotIn("exit_dispatch_ref", json.loads(scaled["sizing"]))
        self.assertNotIn("exit_fill", json.loads(scaled["sizing"]))

        # Full close followed by late BUY reopen removes any stale dispatch ref.
        with transaction(self.db) as c:
            c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",
                      ("wb-entry", "live", "SPY", "BUY", 10, "100.00", "filled", NOW.isoformat(), None))
            c.execute("""UPDATE automation_positions SET status='closed', quantity=0, entry_ref='wb-entry',
                sizing=json_set(sizing,'$.exit_dispatch_ref','stale-close','$.exit_fill',json('{"ref":"stale-close","quantity":4}'),
                                '$.entry_filled_qty',8) WHERE id=?""", (row["id"],))
            pa.reconcile_entry_fill(c, {"ref": "wb-entry", "side": "BUY", "status": "filled",
                                        "filled_qty": "10", "price": "101.00"})
        [reopened] = self.rows("SELECT * FROM automation_positions WHERE id=?", row["id"])
        self.assertEqual((reopened["status"], reopened["quantity"]), ("open", 2))
        self.assertNotIn("exit_dispatch_ref", json.loads(reopened["sizing"]))
        self.assertNotIn("exit_fill", json.loads(reopened["sizing"]))

        # Fixed-plan Webull reversal crash before and after durable ticket commit.
        with transaction(self.db) as c:
            for jid in ("rev-before", "rev-after"):
                c.execute("""INSERT INTO paper_automation_jobs (id, run_id, book, symbol, strategy, interval,
                             candle, cutoff, status) VALUES (?,?,?,?,?,?,?,?,?)""",
                          (jid, run_id, "live", "QQQ", "sma", "1m", f"2026-12-15T15:0{1 if jid=='rev-before' else 2}:00+00:00",
                           NOW.isoformat(), "analyzing"))
            self.assertTrue(pa._claim_webull_exit(c, run_id, "QQQ", "rev-before", "Reviewed sell decision"))
        pa.stop_previous_runs(self.db)
        [before_rec] = self.rows("SELECT * FROM automation_positions WHERE id=?", fixed["id"])
        self.assertEqual((before_rec["status"], before_rec["exit_ref"]), ("open", None))

        with transaction(self.db) as c:
            self.assertTrue(pa._claim_webull_exit(c, run_id, "QQQ", "rev-after", "Reviewed sell decision"))
            c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",
                      ("wb-rev-ticket", "live", "QQQ", "SELL", 5, "199.00", "unconfirmed", NOW.isoformat(), "rev-after"))
        pa.stop_previous_runs(self.db)
        [after_rec] = self.rows("SELECT * FROM automation_positions WHERE id=?", fixed["id"])
        self.assertEqual((after_rec["status"], after_rec["exit_ref"]), ("exiting", "wb-rev-ticket"))

    def test_old_sell_callback_cannot_overwrite_reopened_exit_or_close_new_exposure(self):
        plan = risk.build_exit_plan(100.0, stop_pct=0.05, take_profit_pct=0.10, trail_pct=0.03)
        _, row = self.position(code="SPY", instrument="stock", venue="webull", entry=100, quantity=5, plan=plan)
        with transaction(self.db) as c:
            c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",
                      ("wb-buy-1", "live", "SPY", "BUY", 10, "100.00", "filled", NOW.isoformat(), None))
            c.execute("UPDATE automation_positions SET entry_ref='wb-buy-1', sizing=json_set(sizing,'$.entry_filled_qty',5) WHERE id=?",
                      (row["id"],))
            c.execute("INSERT OR REPLACE INTO sandbox_book (book, fingerprint, snapshot) VALUES ('live','fp',?)",
                      (json.dumps({"cash": "5000", "buying_power": "5000", "option_power": "5000",
                                   "position_details": [{"symbol": "SPY", "shares": "5"}], "broker_orders": []}),))
        [current] = self.rows("SELECT * FROM automation_positions WHERE id=?", row["id"])

        def old_submit(db, book, code, option, side, qty, limit, ref):
            # 1) Old SELL settles & closes while this submit call is still returning.
            with transaction(db) as c:
                c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",
                          (ref, book, code, "SELL", qty, str(limit), "filled", NOW.isoformat(), None))
                c.execute("UPDATE automation_positions SET exit_ref=? WHERE id=?", (ref, row["id"]))
                pa.reconcile_exit_fill(c, {"ref": ref, "side": "SELL", "status": "filled", "price": "94.50"})
            self.assertEqual(pa._settle_exit(db, dict(current, status="exiting", exit_ref=ref), NOW), "closed")
            # 2) Late BUY reopens the position (resetting exit_attempts to 0).
            with transaction(db) as c:
                pa.reconcile_entry_fill(c, {"ref": "wb-buy-1", "side": "BUY", "status": "filled",
                                            "filled_qty": "10", "price": "101.00"})
                # 3) A newer SELL claims attempt=1 with a new dispatch UUID and submitted ticket.
                c.execute("""UPDATE automation_positions SET status='exiting', exit_attempts=1, exit_ref='new-sell-ref',
                    sizing=json_set(sizing,'$.exit_dispatch_ref','new-sell-ref') WHERE id=?""", (row["id"],))
                c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",
                          ("new-sell-ref", book, code, "SELL", 5, "99.00", "submitted", NOW.isoformat(), None))
            return "filled", "old callback returning late"

        with transaction(self.db) as c:
            c.execute("INSERT INTO observations (source, ticker, source_time_ms, received_at_utc, source_message_json) VALUES (?,?,?,?,?)",
                      ("webull", "SPY", NOW_MS, NOW.isoformat(), json.dumps({"price": 100.0})))
        decision = risk.ExitDecision("exit", "stop_loss", 95.0, 100.0, 95.0)
        pa._route_exit(self.db, current, decision, {}, old_submit, NOW)
        [after] = self.rows("SELECT * FROM automation_positions WHERE id=?", row["id"])
        self.assertEqual((after["status"], after["exit_ref"], after["quantity"]), ("exiting", "new-sell-ref", 5))

    def test_partial_scale_out_retries_only_unfilled_tranche_balance(self):
        from backend import exits as exit_mod

        plan = risk.build_exit_plan(100.0, stop_pct=0.05, take_profit_pct=0.20, trail_pct=0.03)
        profile = exit_mod.ExitProfile(horizon="swing", stop_atr=1.0, target_atr=None, trail_atr=None,
                                       breakeven_after_r=None, scale_out=((2.0, 0.4),), signal_reversal=False,
                                       regime_exit=False, max_hold_bars=None, flatten="none", event_exit="none")
        state = exit_mod.open_state(profile, "long", 100.0, 10, 2.0)  # 1R = 2.0, 2R = 104.0, 40% = 4 shares
        exit_state = json.dumps({"profile": profile.to_dict(), "state": state.to_dict(), "pending": None})
        _, row = self.position(code="SPY", instrument="stock", venue="webull", entry=100, quantity=10, plan=plan,
                               opened=NOW - timedelta(minutes=5))
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET exit_state=? WHERE id=?", (exit_state, row["id"]))
            c.execute("INSERT INTO observations (source, ticker, source_time_ms, received_at_utc, source_message_json) VALUES (?,?,?,?,?)",
                      ("webull", "SPY", NOW_MS, NOW.isoformat(), json.dumps({"price": 105.0})))
            c.execute("INSERT OR REPLACE INTO sandbox_book (book, fingerprint, snapshot) VALUES ('live','fp',?)",
                      (json.dumps({"cash": "5000", "buying_power": "5000", "option_power": "5000",
                                   "position_details": [{"symbol": "SPY", "shares": "8"}],
                                   "broker_orders": [{"ref": "so-1", "code": "SPY", "side": "SELL",
                                                      "status": "cancelled", "filled_qty": "2", "price": "105.00"}]}),))
        [pos] = self.rows("SELECT * FROM automation_positions WHERE id=?", row["id"])
        decision, _, _, _, reduce = pa._evaluate_profile(self.db, pos, NOW)
        self.assertEqual((decision.reason, reduce), ("scale_out", (4, 1)))

        # Settle partial 2-of-4 fill.
        data = json.loads(pos["exit_state"])
        data["pending"] = {"quantity": 4, "levels": 1}
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET status='exiting', exit_ref='so-1', exit_state=? WHERE id=?",
                      (json.dumps(data), row["id"]))
            c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",
                      ("so-1", "live", "SPY", "SELL", 4, "105.00", "cancelled", NOW.isoformat(), None))
        self.assertIn((row["id"], "partial"), pa.monitor_exits(self.db, now=NOW))
        [after_partial] = self.rows("SELECT * FROM automation_positions WHERE id=?", row["id"])
        self.assertEqual((after_partial["status"], after_partial["quantity"]), ("open", 8))
        self.assertEqual(json.loads(after_partial["exit_state"])["scale_out_partial"], 2)

        # Next qualifying tick must request only the unfilled 2 shares, not 4.
        decision2, _, _, _, reduce2 = pa._evaluate_profile(self.db, after_partial, NOW + timedelta(seconds=5))
        self.assertEqual((decision2.reason, reduce2), ("scale_out", (2, 1)))

        # Completing those 2 shares books the level and clears scale_out_partial.
        data2 = json.loads(after_partial["exit_state"])
        data2["pending"] = {"quantity": 2, "levels": 1}
        with transaction(self.db) as c:
            c.execute("UPDATE sandbox_book SET snapshot=? WHERE book='live'",
                      (json.dumps({"cash": "5200", "buying_power": "5200", "option_power": "5200",
                                   "position_details": [{"symbol": "SPY", "shares": "6"}],
                                   "broker_orders": [{"ref": "so-2", "code": "SPY", "side": "SELL",
                                                      "status": "filled", "filled_qty": "2", "price": "105.50"}]}),))
            c.execute("UPDATE automation_positions SET status='exiting', exit_ref='so-2', exit_state=? WHERE id=?",
                      (json.dumps(data2), row["id"]))
            c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",
                      ("so-2", "live", "SPY", "SELL", 2, "105.50", "filled", NOW.isoformat(), None))
        self.assertIn((row["id"], "partial"), pa.monitor_exits(self.db, now=NOW + timedelta(seconds=10)))
        [done] = self.rows("SELECT * FROM automation_positions WHERE id=?", row["id"])
        self.assertEqual((done["status"], done["quantity"]), ("open", 6))
        done_state = json.loads(done["exit_state"])
        self.assertEqual(done_state["state"]["scaled_levels_done"], 1)
        self.assertEqual(done_state["scale_out_partial"], 0)

    def test_restart_releases_preparing_webull_ticket_and_keeps_unconfirmed_fenced(self):
        plan = risk.build_exit_plan(100.0, stop_pct=0.05, take_profit_pct=0.10, trail_pct=0.03)
        run_id, prep_pos = self.position(code="SPY", instrument="stock", venue="webull", entry=100, quantity=5, plan=plan)
        with transaction(self.db) as c:
            run = pa._run(c, run_id)
            pa._insert_position(c, run, {"id": None, "symbol": "QQQ"}, code="QQQ", instrument="stock", venue="webull",
                                quantity=5, entry_price=200, plan=plan, sizing={"risk_quantity": 5, "max_loss": "10"},
                                gates={"ok": True, "reasons": []}, opened_at=CLOCK.isoformat())
        [unconf_pos] = self.rows("SELECT * FROM automation_positions WHERE run=? AND symbol='QQQ'", run_id)
        with transaction(self.db) as c:
            c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",
                      ("wb-prep", "live", "SPY", "SELL", 5, "95.00", "preparing", NOW.isoformat(), None))
            c.execute("""UPDATE automation_positions SET status='exiting', exit_ref='wb-prep', exit_attempts=1,
                sizing=json_set(sizing,'$.exit_dispatch_ref','wb-prep') WHERE id=?""", (prep_pos["id"],))
            c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",
                      ("wb-unconf", "live", "QQQ", "SELL", 5, "190.00", "unconfirmed", NOW.isoformat(), None))
            c.execute("""UPDATE automation_positions SET status='exiting', exit_ref='wb-unconf', exit_attempts=1,
                sizing=json_set(sizing,'$.exit_dispatch_ref','wb-unconf') WHERE id=?""", (unconf_pos["id"],))
        pa.stop_previous_runs(self.db)
        [prep_after] = self.rows("SELECT * FROM automation_positions WHERE id=?", prep_pos["id"])
        [unconf_after] = self.rows("SELECT * FROM automation_positions WHERE id=?", unconf_pos["id"])
        [prep_ticket] = self.rows("SELECT status FROM tickets WHERE id='wb-prep'")
        [unconf_ticket] = self.rows("SELECT status FROM tickets WHERE id='wb-unconf'")
        self.assertEqual((prep_after["status"], prep_after["exit_ref"], prep_ticket["status"]), ("open", None, "rejected"))
        self.assertNotIn("exit_dispatch_ref", json.loads(prep_after["sizing"]))
        self.assertEqual((unconf_after["status"], unconf_after["exit_ref"], unconf_ticket["status"]),
                         ("exiting", "wb-unconf", "unconfirmed"))

    def test_restart_fences_a_legacy_remote_claim_with_unknown_dispatch(self):
        _, row = self.position(code=self.CODE, instrument="option", venue="webull",
                               entry=2, quantity=2, plan=self.zero_plan())
        with transaction(self.db) as c:
            c.execute("UPDATE automation_positions SET status='exiting',exit_at=? WHERE id=?",
                      (NOW.isoformat(), row["id"]))
        pa.stop_previous_runs(self.db)
        [position] = self.rows("SELECT * FROM automation_positions WHERE id=?", row["id"])
        self.assertEqual((position["status"], position["exit_ref"]), ("exiting", None))
        self.assertIn("ambiguous after restart", position["note"])
        pa.monitor_exits(self.db, now=NOW, submit=self.submit)
        self.assertEqual(self.submitted, [])

    def test_zero_dte_flatten_after_1530_et(self):
        self.hold_contracts()
        run_id, row = self.position(code=self.CODE, instrument="option", entry=2.0, quantity=2, plan=self.zero_plan())
        state = pa.automation_state(self.db, run_id)
        self.assertEqual(state["positions"][0]["flatten_at"], "2026-12-18T15:30:00-05:00")
        self.assertEqual(state["flatten_at"], "2026-12-18T15:30:00-05:00")
        self.assertTrue(state["positions"][0]["exit_plan"]["zero_dte"])
        # 15:29 ET with a healthy quote: hold.
        before = datetime(2026, 12, 18, 15, 29, tzinfo=EASTERN)
        self.assertEqual(pa.monitor_exits(self.db, now=before, option_quotes=self.quotes(2.1, at=before), submit=self.submit), [])
        self.assertEqual(self.submitted, [])
        # 15:31 ET: mandatory flatten regardless of price.
        after = datetime(2026, 12, 18, 15, 31, tzinfo=EASTERN)
        self.assertEqual(risk.zero_dte_phase(after), "flatten")
        events = pa.monitor_exits(self.db, now=after, option_quotes=self.quotes(2.1, at=after), submit=self.submit)
        self.assertIn((row["id"], "zero_dte_flatten", "closed"), events)
        self.assertEqual(self.submitted, [("live", self.CODE, True, "SELL", 2, Decimal("2.10"))])
        closed = self.rows("SELECT * FROM automation_positions")[0]
        self.assertEqual((closed["status"], closed["exit_reason"], closed["exit_price"]),
                         ("closed", "zero_dte_flatten", "2.10"))

    def test_option_stop_from_bid(self):
        self.hold_contracts()
        _, row = self.position(code=self.CODE, instrument="option", entry=2.0, quantity=2,
                               plan=risk.build_exit_plan(2.0, stop_pct=0.35, take_profit_pct=0.5,
                                                         expiry="2026-12-19"))
        events = pa.monitor_exits(self.db, now=NOW, option_quotes=self.quotes(1.25), submit=self.submit)
        self.assertIn((row["id"], "stop_loss", "closed"), events)
        self.assertEqual(self.submitted[0][3:], ("SELL", 2, Decimal("1.25")))

    def test_failed_submission_reopens_then_retries_after_delay(self):
        self.hold_contracts()
        _, row = self.position(code=self.CODE, instrument="option", entry=2.0, quantity=2, plan=self.zero_plan())
        after = datetime(2026, 12, 18, 15, 31, tzinfo=EASTERN)

        def refuse(*args, **kwargs):
            raise ValueError("No option quote.")

        events = pa.monitor_exits(self.db, now=after, option_quotes=self.quotes(2.1, at=after), submit=refuse)
        self.assertIn((row["id"], "zero_dte_flatten", "failed"), events)
        stored = self.rows("SELECT * FROM automation_positions")[0]
        self.assertEqual((stored["status"], stored["exit_attempts"]), ("open", 1))
        self.assertIn("No option quote", stored["note"])
        self.assertEqual(pa.monitor_exits(self.db, now=after + timedelta(seconds=3),
                                          option_quotes=self.quotes(2.1, at=after), submit=self.submit), [])
        events = pa.monitor_exits(self.db, now=after + timedelta(seconds=11), option_quotes=self.quotes(2.1, at=after),
                                  submit=self.submit)
        self.assertIn((row["id"], "zero_dte_flatten", "closed"), events)

    def test_hold_inside_band_updates_high_water(self):
        self.hold_contracts()
        _, row = self.position(code=self.CODE, instrument="option", entry=2.0, quantity=2,
                               plan=risk.build_exit_plan(2.0, stop_pct=0.35, take_profit_pct=0.5, trail_pct=0.2,
                                                         expiry="2026-12-19"))
        self.assertEqual(pa.monitor_exits(self.db, now=NOW, option_quotes=self.quotes(2.4), submit=self.submit), [])
        self.assertEqual(self.rows("SELECT high_water FROM automation_positions")[0]["high_water"], 2.4)
        events = pa.monitor_exits(self.db, now=NOW, option_quotes=self.quotes(1.95), submit=self.submit)
        self.assertIn((row["id"], "trailing_stop", "closed"), events)   # 2.4 - 0.4 trail = 2.0


class OptionChainLevel1Tests(Case):
    def test_quotes_keep_level1_fields_and_chain_spot_time(self):
        raw = [{"symbol": "SPY261218C00500000", "bid": 2.0, "ask": 2.05, "bid_size": 12, "ask_size": 9,
                "price": 2.02, "quote_time": NOW_MS, "volume": 10, "open_interest": 20, "imp_vol": 0.2}]
        with patch.object(option_chain.webull, "_market_request", lambda *a, **k: raw):
            q = option_chain.quotes(self.db, ["SPY261218C00500000"])["SPY261218C00500000"]
        for key in ("bid", "ask", "bid_size", "ask_size", "last", "quote_time_ms", "recv_ts_ms"):
            self.assertIsNotNone(q[key], key)
        self.assertEqual((q["bid_size"], q["ask_size"], q["last"], q["quote_time_ms"]), (12, 9, 2.02, NOW_MS))
        gate = risk.entry_gates(q, now=NOW, spot_time_ms=NOW_MS)
        self.assertNotIn("missing_bid_size", gate.codes)

        listed = [option_chain.contract("SPY261218C00500000")]
        with patch.object(option_chain.webull, "snapshot", lambda s: {"price": 500.0, "time": NOW_MS}), \
                patch.object(option_chain, "listed", lambda *a, **k: listed), \
                patch.object(option_chain, "today", lambda: datetime(2026, 12, 15).date()), \
                patch.object(option_chain, "_webull_quotes", lambda db, codes: {}):
            chain = option_chain.chain(self.db, "SPY")
        self.assertEqual(chain["spot_time"], NOW_MS)


if __name__ == "__main__":
    unittest.main()
