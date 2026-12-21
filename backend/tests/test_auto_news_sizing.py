"""Automatic news relevance (news_mode auto/off) and risk-based automation sizing. Deterministic, no network:
news uses a mocked httpx transport and a mocked AI judge; sizing is pure Python."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import os
from unittest.mock import patch

from pydantic import ValidationError

from backend import decisions, news, paper_automation as pa, risk
from backend.decisions import SnapshotRequest
from backend.news import httpx
from backend.paper import transaction
from backend.tests.test_decisions_prompt import DecisionCase, Provider, facts
from backend.tests.test_wave2_automation import CLOCK, Case, trade

SECRET = "sk-test-SECRET-massive-auto"


def headline(index, *, ticker="AAPL", hours_ago=1.0, title=None, keywords=("markets",)):
    when = datetime.now(UTC) - timedelta(hours=hours_ago)
    return {"id": f"n-{ticker}-{index}", "title": title or f"{ticker} headline {index}", "description": "d",
            "published_utc": when.strftime("%Y-%m-%dT%H:%M:%SZ"), "article_url": "https://example.com/a",
            "tickers": [ticker], "keywords": list(keywords), "publisher": {"name": "Wire"}, "insights": []}


class Transport:
    """Mock Massive endpoint: ticker requests get ``ticker_items``, market requests get ``market_items``."""
    def __init__(self, ticker_items=(), market_items=(), status=200):
        self.ticker_items, self.market_items, self.status = list(ticker_items), list(market_items), status
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        items = self.ticker_items if "ticker" in dict(request.url.params) else self.market_items
        return httpx.Response(self.status, json={"status": "OK", "results": items})


class Judge:
    def __init__(self, reply=None, error=None):
        self.reply = reply or {"material": True, "reason": "earnings", "horizon": "intraday"}
        self.error = error
        self.payloads = []

    def __call__(self, payload):
        self.payloads.append(payload)
        if self.error:
            raise self.error
        return dict(self.reply)


class NewsBase:
    def use(self, transport):
        news.install_transport(httpx.MockTransport(transport))
        return transport

    def reset_news(self):
        news.close()
        news._transport_override[0] = None
        news.clear_cache()
        news.clear_relevance_cache()


# --------------------------------------------------------------------------- sizing (pure)

class SizeEntryTests(Case):
    def test_formula_across_equity_and_risk_levels(self):
        for equity, level, expected in [("1000", "conservative", 3), ("1000", "balanced", 6), ("1000", "aggressive", 9),
                                        ("25000", "balanced", 165), ("250000", "aggressive", 2483)]:
            out = risk.size_entry(equity, risk.RISK_PCT[level], 1.5, price=10, slippage=0.01, max_position_pct=1.0)
            self.assertEqual((out["quantity"], out["limited_by"]), (expected, "risk"), (equity, level))
            self.assertEqual(Decimal(out["dollars_at_risk"]), Decimal("1.51") * expected)

    def test_caps_cash_notional_and_max_quantity(self):
        out = risk.size_entry(10_000, 0.01, 0.5, price=100, cash=300, max_position_pct=1.0)
        self.assertEqual((out["risk_quantity"], out["cash_quantity"], out["quantity"], out["limited_by"]),
                         (200, 3, 3, "cash"))
        out = risk.size_entry(10_000, 0.01, 0.5, price=100, cash=10_000, max_position_pct=0.25)
        self.assertEqual((out["quantity"], out["limited_by"]), (25, "notional"))
        out = risk.size_entry(10_000, 0.01, 0.5, price=100, cash=10_000, max_position_pct=0.25, held_notional=2_000)
        self.assertEqual((out["quantity"], out["limited_by"]), (5, "notional"))
        out = risk.size_entry(10_000, 0.01, 0.5, price=100, cash=10_000, max_position_pct=1.0, max_quantity=7)
        self.assertEqual((out["quantity"], out["limited_by"]), (7, "max_quantity"))

    def test_zero_when_invalid(self):
        for kwargs in [dict(equity=0), dict(equity=-5), dict(equity=None), dict(stop=0), dict(stop=-1),
                       dict(price=0), dict(risk_pct=0), dict(risk_pct=2), dict(equity="nan")]:
            args = dict(equity=10_000, risk_pct=0.01, stop=1.0, price=50) | kwargs
            out = risk.size_entry(args["equity"], args["risk_pct"], args["stop"], price=args["price"])
            self.assertEqual(out["quantity"], 0, kwargs)
            self.assertTrue(out["reason"], kwargs)
        self.assertEqual(risk.size_entry(10_000, 0.01, 1.0, price=50, cash=0)["quantity"], 0)

    def test_options_multiplier_100(self):
        # floor(10,000 * 1% / ((2.00 * 0.35 + 0.025) * 100)) = floor(100 / 72.5) = 1
        out = risk.size_entry(10_000, 0.01, 0.70, price=2.0, slippage=0.025, multiplier=100, max_position_pct=1.0)
        self.assertEqual((out["quantity"], out["multiplier"]), (1, 100))
        self.assertEqual(out["dollars_at_risk"], "72.50")
        self.assertEqual(out["notional"], "200.00")
        small = risk.size_entry(5_000, 0.01, 0.70, price=2.0, slippage=0.025, multiplier=100)
        self.assertEqual(small["quantity"], 0)
        self.assertIn("contract", small["reason"])

    def test_option_size_and_plan_applies_position_cap(self):
        quote = {"expiry": "2026-12-31", "bid": 1.95, "ask": 2.05}
        now = datetime(2026, 12, 15, 16, 0, tzinfo=UTC)
        wide = pa.option_strategy.size_and_plan(quote, Decimal("2.05"), "100000", risk_pct=0.01, now=now,
                                                buying_power=Decimal("100000"), max_position_pct=1.0)
        capped = pa.option_strategy.size_and_plan(quote, Decimal("2.05"), "100000", risk_pct=0.01, now=now,
                                                  buying_power=Decimal("100000"), max_position_pct=0.01)
        self.assertGreater(wide["quantity"], capped["quantity"])
        self.assertEqual(capped["quantity"], 4)            # floor(1,000 / 205)
        self.assertEqual(capped["sizing"]["limited_by"], "notional")
        self.assertEqual(capped["sizing"]["multiplier"], 100)

    def test_reduce_quantity_is_a_fraction_of_the_position(self):
        self.assertEqual([risk.reduce_quantity(h, 0.5) for h in (0, 1, 2, 7, 100)], [0, 1, 1, 3, 50])
        self.assertEqual(risk.reduce_quantity(10, 1.0), 10)
        self.assertEqual(risk.reduce_quantity(10, None), 5)
        self.assertEqual(risk.reduce_quantity(10, 5), 10)

    def test_policy_no_longer_multiplies_fixed_sizes(self):
        data = {"order_size": 2, "sell_size": 2, "account": {"shares": 5}}
        risk.apply_policy(data, "aggressive")
        self.assertEqual((data["order_size"], data["sell_size"], data["risk_pct"]), (2, 2, 0.015))
        self.assertNotIn("triple", " ".join(risk.POLICIES.values()).lower())


class DecisionSizingTests(DecisionCase):
    def sized(self, **sizing):
        return {"quantity": 7, "dollars_at_risk": "10.57", "stop_distance": 1.5, "equity": "1000",
                "reduce_fraction": 0.5} | sizing

    def test_buy_uses_risk_quantity_not_order_size(self):
        data = facts()
        data["sizing"] = self.sized()
        self.assertEqual(decisions._validate("buy", data), (7, None))
        data["sizing"] = self.sized(quantity=0, reason="Risk budget is smaller than one share's stop loss.")
        self.assertEqual(decisions._validate("buy", data), (None, "Risk budget is smaller than one share's stop loss."))

    def test_reduce_is_fraction_and_close_is_whole_position(self):
        data = facts(crossover="down", shares=9)
        data["sizing"] = self.sized(reduce_fraction=0.34)
        self.assertEqual(decisions._validate("sell", data), (3, None))
        self.assertEqual(decisions._validate("close", data), (9, None))
        flat = facts(crossover="down", shares=0)
        flat["sizing"] = self.sized()
        self.assertEqual(decisions._validate("sell", flat)[0], None)

    def test_legacy_snapshot_without_sizing_keeps_order_size(self):
        self.assertEqual(decisions._validate("buy", facts()), (1, None))


class ExitQuantityTests(Case):
    def test_sell_signal_closes_managed_quantity_or_whole_position(self):
        run_id = self.start(mode="sma")["run"]["id"]
        with transaction(self.db) as c:
            self.assertEqual(pa._exit_quantity(c, run_id, "AAPL", 8), 8)
            run = pa._run(c, run_id)
            job = {"id": "j1", "symbol": "AAPL"}
            c.execute("""INSERT INTO paper_automation_jobs (id, run_id, book, symbol, interval, strategy, candle, cutoff,
                         status) VALUES ('j1', ?, 'live', 'AAPL', '1m', ?, '2026-12-15T15:00:00Z',
                         '2026-12-15T15:01:00Z', 'filled')""", (run_id, run["strategy"]))
            plan = risk.build_exit_plan(100.0, stop_distance=1.0)
            pa._insert_position(c, run, job, code="AAPL", instrument="stock", venue="local", quantity=3,
                                entry_price=100.0, plan=plan, sizing={}, gates={}, opened_at="2026-12-15T15:01:00Z")
            self.assertEqual(pa._exit_quantity(c, run_id, "AAPL", 8), 3)
            self.assertEqual(pa._exit_quantity(c, run_id, "AAPL", 2), 2)


class EquityTests(Case):
    def test_equity_is_cash_plus_marked_positions(self):
        trade(self.db, "AAPL", 50.0, CLOCK - timedelta(minutes=5))
        self.start(mode="sma")
        with transaction(self.db) as c:
            c.execute("UPDATE paper_accounts SET cash='900', shares=4, cost_basis='160', symbol='AAPL' WHERE id='live'")
            out = pa.portfolio_equity(c, "live")
        self.assertEqual(Decimal(out["equity"]), Decimal("1100"))       # 900 + 4 * 50
        self.assertEqual(Decimal(out["held"]["AAPL"]), Decimal("200"))

    def test_remote_basis_uses_broker_value(self):
        basis = pa._remote_basis({"value": "25000", "cash": "5000", "venue": "Webull paper",
                                  "positions": [{"symbol": "SPY", "value": "20000"}]})
        self.assertEqual((basis["equity"], basis["cash"], basis["held"]), ("25000", "5000", {"SPY": "20000"}))
        self.assertIsNone(pa._remote_basis(None))


# --------------------------------------------------------------------------- news mode (API compat)

class NewsModeSettingsTests(Case):
    def test_default_is_auto_and_legacy_flag_maps(self):
        self.assertEqual(pa.AutomationStart().news_mode, "auto")
        self.assertEqual(pa.AutomationStart(ignore_news=True).news_mode, "off")
        self.assertEqual(pa.AutomationStart(ignore_news=False).news_mode, "auto")
        self.assertEqual(pa.AutomationStart(news_mode="off", ignore_news=False).news_mode, "off")
        self.assertIs(pa.AutomationStart(news_mode="off").ignore_news, True)
        with self.assertRaises(ValidationError):
            pa.AutomationStart(news_mode="always")

    def test_mode_round_trips_through_run_settings(self):
        state = self.start(news_mode="off", mode="openai")
        self.assertEqual((state["news_mode"], state["ignore_news"]), ("off", True))
        self.assertEqual(state["symbols"][0]["news"]["status"], "off")
        state = self.start(mode="openai")
        self.assertEqual((state["news_mode"], state["ignore_news"]), ("auto", False))
        self.assertEqual(state["symbols"][0]["news"]["status"], "pending")

    def test_resolve_news_mode(self):
        self.assertEqual(news.resolve_news_mode("AUTO"), "auto")
        self.assertEqual(news.resolve_news_mode(None, True), "off")
        self.assertEqual(news.resolve_news_mode(None, None), "off")      # no run policy, BULLWARD_AI_NEWS unset
        with patch.dict(os.environ, {news.ENABLE_NAME: "1"}):
            self.assertEqual(news.resolve_news_mode(None, None), "auto")
        with self.assertRaises(ValueError):
            news.resolve_news_mode("sometimes")


# --------------------------------------------------------------------------- automatic relevance

class DecisionNewsTests(NewsBase, Case):
    def setUp(self):
        super().setUp()
        self.key = patch.dict(os.environ, {news.KEY_NAME: SECRET})
        self.key.start()
        self.reset_news()

    def tearDown(self):
        self.reset_news()
        self.key.stop()
        super().tearDown()

    def test_off_never_fetches_or_judges(self):
        transport, judge = self.use(Transport([headline(1)])), Judge()
        state = news.decision_news("AAPL", news_mode="off", judge=judge)
        self.assertEqual((state["used"], state["status"]), (False, "off"))
        self.assertFalse(transport.requests)
        self.assertFalse(judge.payloads)

    def test_unconfigured_skips_fetch(self):
        transport, judge = self.use(Transport([headline(1)])), Judge()
        with patch.dict(os.environ, {news.KEY_NAME: ""}):
            state = news.decision_news("AAPL", judge=judge)
        self.assertEqual((state["used"], state["status"]), (False, "unconfigured"))
        self.assertFalse(transport.requests)
        self.assertFalse(judge.payloads)

    def test_prefilter_without_recent_relevant_news_makes_no_ai_call(self):
        old = headline(1, hours_ago=30)
        other = headline(2, ticker="MSFT", keywords=("software",))
        self.use(Transport([old], [other]))
        judge = Judge()
        state = news.decision_news("AAPL", judge=judge)
        self.assertEqual((state["used"], state["status"]), (False, "no_news"))
        self.assertFalse(judge.payloads)
        self.assertIn("No recent", state["reason"])

    def test_material_news_is_used_and_cached_per_symbol(self):
        transport = self.use(Transport([headline(1, title="Apple beats earnings estimates")],
                                       [headline(9, ticker="SPY", title="Fed holds rates steady")]))
        judge = Judge()
        first = news.decision_news("AAPL", judge=judge, context={"interval": "1m", "signal": "up", "position": "flat"})
        self.assertTrue(first["used"])
        self.assertEqual((first["status"], first["category"], first["horizon"]), ("judged", "earnings", "intraday"))
        self.assertIn("Earnings", first["reason"])
        self.assertIn("Apple beats", first["summary"])
        payload, = judge.payloads
        self.assertEqual(payload["symbol"], "AAPL")
        self.assertEqual(payload["signal"], "up")
        self.assertNotIn("url", json.dumps(payload))
        second = news.decision_news("AAPL", judge=judge)
        self.assertTrue(second["cached"])
        self.assertEqual(len(judge.payloads), 1)                     # never re-judged inside the TTL
        self.assertEqual(len(transport.requests), 2)                 # fetches are cached too

    def test_not_material_keeps_news_out(self):
        self.use(Transport([headline(1)]))
        state = news.decision_news("AAPL", judge=Judge({"material": False, "reason": "none", "horizon": "none"}))
        self.assertEqual((state["used"], state["summary"], state["material"]), (False, "", False))
        self.assertIn("not material", state["reason"])

    def test_judge_failure_or_malformed_reply_degrades_to_price_only(self):
        self.use(Transport([headline(1)]))
        failing = Judge(error=RuntimeError("provider down"))
        state = news.decision_news("AAPL", judge=failing)
        self.assertEqual((state["used"], state["status"]), (False, "judge_error"))
        news.clear_relevance_cache()
        state = news.decision_news("AAPL", judge=Judge({"material": "maybe", "reason": "x", "horizon": "y"}))
        self.assertEqual((state["used"], state["status"]), (False, "judge_error"))
        self.assertNotIn(SECRET, repr(state))

    def test_fetch_failure_degrades(self):
        self.use(Transport(status=500))
        judge = Judge()
        state = news.decision_news("AAPL", judge=judge)
        self.assertEqual((state["used"], state["status"]), (False, "unavailable"))
        self.assertFalse(judge.payloads)

    def test_new_headline_set_is_judged_again(self):
        transport = self.use(Transport([headline(1)]))
        judge = Judge()
        news.decision_news("AAPL", judge=judge)
        transport.ticker_items = [headline(2, title="Apple guidance cut")]
        news.clear_cache()                                           # fetch TTL expired
        news.decision_news("AAPL", judge=judge)
        self.assertEqual(len(judge.payloads), 2)


class RequestDecisionNewsTests(NewsBase, DecisionCase):
    def setUp(self):
        super().setUp()
        self.key = patch.dict(os.environ, {news.KEY_NAME: SECRET})
        self.key.start()
        self.reset_news()

    def tearDown(self):
        self.reset_news()
        self.key.stop()
        super().tearDown()

    def test_auto_includes_material_news_in_prompt(self):
        self.use(Transport([headline(1, title="Apple beats earnings estimates")]))
        provider = Provider()
        result = decisions.request_decision(self.db, self.snapshot(policy={"news_mode": "auto"}), ask=provider,
                                            news_judge=Judge())
        self.assertTrue(result["news"]["used"])
        self.assertIn("Apple beats", provider.calls[0]["snapshot"]["news"])
        self.assertEqual(result["status"], "valid")

    def test_auto_without_material_news_sends_price_only_prompt(self):
        self.use(Transport([headline(1)]))
        provider = Provider()
        result = decisions.request_decision(self.db, self.snapshot(policy={"news_mode": "auto"}), ask=provider,
                                            news_judge=Judge({"material": False, "reason": "none", "horizon": "none"}))
        self.assertFalse(result["news"]["used"])
        self.assertEqual(result["news"]["summary"], "")
        self.assertNotIn("news", provider.calls[0]["snapshot"])

    def test_off_policy_and_legacy_ignore_flag_skip_news(self):
        transport = self.use(Transport([headline(1)]))
        judge = Judge()
        for policy in ({"news_mode": "off"}, {"ignore_news": True}):
            result = decisions.request_decision(self.db, self.snapshot(policy=policy), ask=Provider(), news_judge=judge)
            self.assertNotIn("news", result)
        self.assertFalse(transport.requests)
        self.assertFalse(judge.payloads)

    def test_default_judge_uses_compact_choice_questions(self):
        seen = []

        def ask(snapshot, questions, image=None, context=None):
            seen.append(questions)
            return {"answers": [{"type": "choice", "name": "material", "choice": "yes"},
                                {"type": "choice", "name": "reason", "choice": "macro"},
                                {"type": "choice", "name": "horizon", "choice": "intraday"}]}
        verdict = decisions.judge_news_relevance({"symbol": "AAPL", "headlines": "- x"}, ask=ask)
        self.assertEqual(verdict, {"material": True, "reason": "macro", "horizon": "intraday"})
        self.assertEqual([q["name"] for q in seen[0]], ["material", "reason", "horizon"])
        self.assertTrue(all(q["type"] == "choice" for q in seen[0]))

        def broken(snapshot, questions, image=None, context=None):
            raise decisions.ProviderFailure("timeout", "slow")
        with self.assertRaises(decisions.ProviderFailure):
            decisions.judge_news_relevance({"symbol": "AAPL", "headlines": "- x"}, ask=broken)


class RunInsightTests(NewsBase, Case):
    """claim_candle -> analyze_candle with a mocked provider, transport and judge; state shows news and sizing."""

    def setUp(self):
        super().setUp()
        self.key = patch.dict(os.environ, {news.KEY_NAME: SECRET})
        self.key.start()
        self.reset_news()

    def tearDown(self):
        self.reset_news()
        self.key.stop()
        super().tearDown()

    def test_openai_run_reports_news_use_and_sizing(self):
        self.use(Transport([headline(1, title="Apple beats earnings estimates")]))
        start = CLOCK.replace(second=0, microsecond=0) - timedelta(minutes=10)
        for minute, price in enumerate([10, 10, 10, 9, 9, 12, 12, 12, 12]):
            at = start + timedelta(minutes=minute, seconds=5)
            trade(self.db, "AAPL", price, at)
            trade(self.db, "AAPL", price + 0.05, at + timedelta(seconds=20))
        state = self.start(mode="openai")
        run_id = state["run"]["id"]
        with transaction(self.db) as c:
            c.execute("UPDATE paper_automation_runs SET started_at=? WHERE id=?", (start.isoformat(), run_id))
        claimed = pa.claim_candle(self.db, run_id, SnapshotRequest(symbol="AAPL", timestamp=start + timedelta(minutes=5)),
                                  "Webull")
        self.assertEqual(claimed["status"], "awaiting_capture", claimed)
        sizing = claimed["snapshot"]["facts"]["sizing"]
        self.assertGreaterEqual(sizing["quantity"], 1)
        risk = (Decimal(str(sizing["stop_distance"])) + Decimal("0.01")) * sizing["quantity"]
        self.assertEqual(Decimal(sizing["dollars_at_risk"]), risk.quantize(Decimal("0.01")))
        judge = Judge()
        decide = lambda db, sid, image_url=None: decisions.request_decision(db, sid, ask=Provider(), news_judge=judge)
        pa.analyze_candle(self.db, run_id, claimed["id"], pa.AutomationAnalysis(), decide)
        state = pa.automation_state(self.db, run_id)
        entry = state["symbols"][0]
        self.assertTrue(entry["news"]["used"])
        self.assertIn("Earnings", entry["news"]["reason"])
        self.assertEqual(state["news_used"], ["AAPL"])
        self.assertEqual(entry["sizing"]["quantity"], sizing["quantity"])
        self.assertEqual(state["jobs"][0]["news"]["used"], True)
        self.assertEqual(len(judge.payloads), 1)
